#!/usr/bin/env python3
# rf_monitor.py - RTL-SDR repeater monitor
# Copyright (C) 2026 Lothar Felten <lothar.felten@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later
"""
rf_monitor.py - monitor NFM channels with an RTL-SDR, record activity.

Pipeline (everything in-process, no external binaries except optional scp):
  librtlsdr (ctypes, 960 kS/s I/Q, covers several channels at once)
    -> per channel: mix down, decimate to 48 kHz, 7 kHz channel filter (scipy)
    -> FM discriminator, decimate to 24 kHz audio
    -> noise-squelch detector
    -> temporary WAV while the channel is busy
    -> filters + MP3 (mono, VBR) via libmp3lame (ctypes) once it ends
    -> HTML pages (day timeline + overview) regenerated
    -> optional upload to a server: rsync over ssh (scp as fallback)

Output layout (one channel):
  <outdir>/index.html                          overview of all days
  <outdir>/YYYY_MM_DD/index.html               24 h timeline, click to play
  <outdir>/YYYY_MM_DD/track_YYYYMMDD_HHMMSS.mp3
  <outdir>/YYYY_MM_DD/day.json                 cached track list for the overview
With several channels, each gets that layout in <outdir>/<LABEL>/, and
<outdir>/index.html shows today's activity of all channels.

Multiple channels:
  All channels must lie within ~760 kHz of each other (one RTL-SDR capture).
  The tuner is placed so that no channel sits on the DC spike or on the
  I/Q-imbalance mirror image of another channel.

Activity detection ("noise squelch"):
  Without a carrier, an FM demodulator outputs loud broadband noise. When a
  carrier is present the noise is "quieted". Speech sits below ~3 kHz, so the
  power in a 4.5-7 kHz band is a robust carrier indicator, independent of
  what is said. The idle noise level is learned automatically (loudest level
  seen in a sliding window of idle time); the channel counts as busy when the HF noise is
  --margin dB below that. Use --threshold for a fixed absolute level instead,
  and --levels to watch the live values while tuning.

Dependencies (Debian): librtlsdr0 libmp3lame0 python3-numpy python3-scipy
                       openssh-client, rsync (only for --rsync / --scp)

Examples (DB0WA, Aachen, 2m output 145.7875 MHz):
  ./rf_monitor.py -f 145.7875M -o ~/recordings --rsync user@server:/srv/rf/
  ./rf_monitor.py -f 145.7875M:DB0WA -f 145.725M:PI3ZLB \
                  -f 145.775M:ON0LB -f 145.65M:ON0LG -o ~/recordings
"""

import argparse
import collections
import ctypes
import ctypes.util
import datetime as dt
import html
import json
import logging
import math
import os
import queue
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import wave

import numpy as np
from scipy import signal as sps

AUDIO_RATE = 24000             # recorded audio sample rate (Hz)
IF_RATE = 48000                # rate of the channel-filtered I/Q signal
SDR_RATE = 960000              # RTL-SDR sample rate (20 x IF_RATE)
DC_GUARD = 50000               # min. distance of a channel from the tuner centre
IMAGE_SEP = 25000              # min. distance of a channel from another's mirror image
MAX_OFFSET = 380000            # max. distance of a channel from the tuner centre
CHANNEL_BW = 7000              # one-sided channel filter cutoff (12.5 kHz NFM)
MAX_DEVIATION = 5000           # deviation that maps to 0.5 full scale
READ_BYTES = 2 * 49152         # ~51 ms of I/Q per USB read (multiple of 512)
BLOCK = 1200                   # 50 ms squelch analysis blocks @ 24 kHz
BLOCK_SEC = BLOCK / AUDIO_RATE
HF_BAND = (4500.0, 7000.0)     # band used for noise measurement

log = logging.getLogger("rf_monitor")


def load_lib(name, fallback):
    path = ctypes.util.find_library(name) or fallback
    try:
        return ctypes.CDLL(path)
    except OSError as e:
        sys.exit(f"cannot load {fallback} ({e}) - install the Debian package "
                 f"{'librtlsdr0' if name == 'rtlsdr' else 'libmp3lame0'}")


# --------------------------------------------------------------------------
# RTL-SDR via librtlsdr
# --------------------------------------------------------------------------
class RtlSdr:
    def __init__(self, index, centre, gain, ppm):
        lib = self.lib = load_lib("rtlsdr", "librtlsdr.so.0")
        lib.rtlsdr_open.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint32]
        lib.rtlsdr_get_device_name.restype = ctypes.c_char_p
        lib.rtlsdr_get_device_name.argtypes = [ctypes.c_uint32]
        for fn, args in (
            ("rtlsdr_close", []),
            ("rtlsdr_set_sample_rate", [ctypes.c_uint32]),
            ("rtlsdr_set_center_freq", [ctypes.c_uint32]),
            ("rtlsdr_set_freq_correction", [ctypes.c_int]),
            ("rtlsdr_set_tuner_gain_mode", [ctypes.c_int]),
            ("rtlsdr_set_tuner_gain", [ctypes.c_int]),
            ("rtlsdr_get_tuner_gains", [ctypes.POINTER(ctypes.c_int)]),
            ("rtlsdr_set_agc_mode", [ctypes.c_int]),
            ("rtlsdr_reset_buffer", []),
            ("rtlsdr_read_sync", [ctypes.c_void_p, ctypes.c_int,
                                  ctypes.POINTER(ctypes.c_int)]),
        ):
            getattr(lib, fn).argtypes = [ctypes.c_void_p] + args
            getattr(lib, fn).restype = ctypes.c_int

        if lib.rtlsdr_get_device_count() <= index:
            raise RuntimeError(f"RTL-SDR device {index} not found")
        self.dev = ctypes.c_void_p()
        if lib.rtlsdr_open(ctypes.byref(self.dev), index) < 0:
            raise RuntimeError(f"cannot open RTL-SDR device {index} (busy?)")
        log.info("opened %s", lib.rtlsdr_get_device_name(index).decode())

        self._check(lib.rtlsdr_set_sample_rate(self.dev, SDR_RATE), "sample rate")
        if ppm:
            lib.rtlsdr_set_freq_correction(self.dev, ppm)
        self._check(lib.rtlsdr_set_center_freq(self.dev, centre), "frequency")
        lib.rtlsdr_set_agc_mode(self.dev, 0)
        if gain is None:
            lib.rtlsdr_set_tuner_gain_mode(self.dev, 0)
            log.info("tuner gain: auto")
        else:
            n = lib.rtlsdr_get_tuner_gains(self.dev, None)
            gains = (ctypes.c_int * max(n, 1))()
            lib.rtlsdr_get_tuner_gains(self.dev, gains)
            best = min(gains[:n], key=lambda g: abs(g - gain * 10))
            lib.rtlsdr_set_tuner_gain_mode(self.dev, 1)
            self._check(lib.rtlsdr_set_tuner_gain(self.dev, best), "gain")
            log.info("tuner gain: %.1f dB", best / 10)
        lib.rtlsdr_reset_buffer(self.dev)

        self.queue = queue.Queue(maxsize=100)   # ~5 s of buffering
        self.error = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()

    @staticmethod
    def _check(rc, what):
        if rc < 0:
            raise RuntimeError(f"failed to set {what} ({rc})")

    def _reader(self):
        buf = (ctypes.c_uint8 * READ_BYTES)()
        n_read = ctypes.c_int()
        while not self._stop.is_set():
            rc = self.lib.rtlsdr_read_sync(self.dev, buf, READ_BYTES,
                                           ctypes.byref(n_read))
            if rc < 0 or n_read.value == 0:
                self.error = f"read failed ({rc})"
                self.queue.put(None)
                return
            data = np.frombuffer(buf, dtype=np.uint8, count=n_read.value).copy()
            try:
                self.queue.put_nowait(data)
            except queue.Full:
                log.warning("processing too slow, dropping samples")

    def read(self, timeout=1.0):
        """Return complex64 I/Q samples, or None if the device failed."""
        data = self.queue.get(timeout=timeout)
        if data is None:
            raise RuntimeError(self.error)
        iq = data.astype(np.float32).view(np.complex64)  # pairs -> I + jQ
        return (iq - (127.5 + 127.5j)) / 127.5

    def close(self):
        self._stop.set()
        self._thread.join(timeout=2)
        self.lib.rtlsdr_close(self.dev)


# --------------------------------------------------------------------------
# DSP
# --------------------------------------------------------------------------
class Decimator:
    """Stateful FIR low-pass + decimation (polyphase: only kept outputs are computed)."""

    def __init__(self, factor, cutoff, rate, taps, dtype=np.complex64):
        self.factor = factor
        self.h = sps.firwin(taps, cutoff, fs=rate).astype(np.float32)
        self.hist = np.zeros(taps - 1, dtype=dtype)   # last inputs of the previous call
        self.phase = 0                                # index in x of the next output

    def __call__(self, x):
        m, t = self.factor, len(self.h)
        start = t - 1 + self.phase                    # first output, in hist+x coordinates
        pad = -start % m                              # align it with upfirdn's output grid
        buf = np.concatenate((np.zeros(pad, dtype=self.hist.dtype), self.hist, x))
        k0 = (start + pad) // m
        n = max(0, (len(buf) - 1 - start - pad) // m + 1)
        y = sps.upfirdn(self.h, buf, down=m)[k0:k0 + n]
        self.hist = buf[len(buf) - (t - 1):].copy()
        self.phase = (self.phase - len(x)) % m
        return y


class FmReceiver:
    """I/Q at SDR_RATE -> NFM-demodulated audio at AUDIO_RATE (float32).

    offset: channel frequency minus tuner centre frequency, in Hz.
    """

    def __init__(self, offset):
        # Oscillator that shifts the channel to 0 Hz. offset is an integer, so
        # the waveform repeats after SDR_RATE/gcd samples: precompute one period.
        period = SDR_RATE // math.gcd(abs(offset), SDR_RATE)
        n = np.arange(period)
        self.osc = np.exp(-2j * np.pi * offset * n / SDR_RATE).astype(np.complex64)
        self.osc_tiled = self.osc
        self.n = 0
        self.dec1 = Decimator(5, 40000, SDR_RATE, 31)        # 960k -> 192k
        self.dec2 = Decimator(4, 12000, SDR_RATE // 5, 63)   # 192k -> 48k
        self.chan = Decimator(1, CHANNEL_BW, IF_RATE, 101)   # channel filter
        self.adec = Decimator(2, 9000, IF_RATE, 41, np.float32)  # 48k -> 24k audio
        self.last = np.complex64(1)
        self.scale = 0.5 / (2 * np.pi * MAX_DEVIATION / IF_RATE)

    def __call__(self, iq):
        period = len(self.osc)
        if len(self.osc_tiled) < self.n + len(iq):
            self.osc_tiled = np.tile(self.osc, -(-(period + len(iq)) // period))
        x = iq * self.osc_tiled[self.n:self.n + len(iq)]
        self.n = (self.n + len(iq)) % period
        x = self.chan(self.dec2(self.dec1(x)))
        # Polar discriminator.
        prev = np.concatenate(([self.last], x[:-1]))
        self.last = x[-1]
        audio = np.angle(x * np.conj(prev)).astype(np.float32) * self.scale
        return self.adec(audio).astype(np.float32)


class NoiseSquelch:
    """Decides 'busy' / 'idle' per 50 ms block with hysteresis."""

    def __init__(self, margin_db, threshold_db, open_ms, hang_ms, learn_sec):
        self.margin = margin_db
        self.fixed_threshold = threshold_db
        self.open_blocks = max(1, int(open_ms / 1000 / BLOCK_SEC))
        self.hang_blocks = max(1, int(hang_ms / 1000 / BLOCK_SEC))
        self.window = np.hanning(BLOCK).astype(np.float32)
        freqs = np.fft.rfftfreq(BLOCK, 1 / AUDIO_RATE)
        self.band = (freqs >= HF_BAND[0]) & (freqs <= HF_BAND[1])
        # Idle-noise learning: 1-second medians, keep the loudest of the window.
        self.sec_acc = []
        self.history = collections.deque(maxlen=max(10, int(learn_sec)))
        self.below = 0
        self.above = 0
        self.busy = False
        self.level = 0.0

    @property
    def idle_level(self):
        return max(self.history) if self.history else None

    @property
    def threshold(self):
        if self.fixed_threshold is not None:
            return self.fixed_threshold
        idle = self.idle_level
        return None if idle is None else idle - self.margin

    def update(self, block: np.ndarray) -> bool:
        spec = np.abs(np.fft.rfft(block * self.window)) ** 2
        self.level = float(10 * np.log10(spec[self.band].mean() + 1e-20))

        # Only learn from idle time: if quieted levels entered the history, a
        # transmission longer than the learn window would become the new
        # "idle" level and the squelch would close mid-transmission.
        if self.busy:
            self.sec_acc.clear()
        else:
            self.sec_acc.append(self.level)
        if len(self.sec_acc) * BLOCK_SEC >= 1.0:
            self.history.append(float(np.median(self.sec_acc)))
            self.sec_acc.clear()

        thr = self.threshold
        if thr is None:  # still learning the idle noise level
            return False

        if self.level < thr:
            self.below += 1
            self.above = 0
        else:
            self.above += 1
            self.below = 0

        if not self.busy and self.below >= self.open_blocks:
            self.busy = True
        elif self.busy and self.above >= self.hang_blocks:
            self.busy = False
        return self.busy


# --------------------------------------------------------------------------
# MP3 encoding via libmp3lame
# --------------------------------------------------------------------------
class Mp3Encoder:
    _lib = None

    @classmethod
    def lib(cls):
        if cls._lib is None:
            lib = load_lib("mp3lame", "libmp3lame.so.0")
            lib.lame_init.restype = ctypes.c_void_p
            vp, ci = ctypes.c_void_p, ctypes.c_int
            for fn, args in (
                ("lame_set_num_channels", [ci]),
                ("lame_set_in_samplerate", [ci]),
                ("lame_set_mode", [ci]),
                ("lame_set_VBR", [ci]),
                ("lame_set_VBR_q", [ci]),
                ("lame_set_bWriteVbrTag", [ci]),
                ("lame_init_params", []),
                ("lame_encode_buffer", [ctypes.c_void_p, ctypes.c_void_p, ci,
                                        ctypes.c_void_p, ci]),
                ("lame_encode_flush", [ctypes.c_void_p, ci]),
                ("lame_get_lametag_frame", [ctypes.c_void_p, ctypes.c_size_t]),
                ("lame_close", []),
            ):
                getattr(lib, fn).argtypes = [vp] + args
                getattr(lib, fn).restype = ci
            lib.lame_get_lametag_frame.restype = ctypes.c_size_t
            cls._lib = lib
        return cls._lib

    @classmethod
    def encode(cls, pcm: np.ndarray, rate: int, quality: int, path: str):
        """Encode mono int16 PCM to a VBR MP3 file (with Xing/LAME tag)."""
        lib = cls.lib()
        gfp = lib.lame_init()
        if not gfp:
            raise RuntimeError("lame_init failed")
        try:
            lib.lame_set_num_channels(gfp, 1)
            lib.lame_set_in_samplerate(gfp, rate)
            lib.lame_set_mode(gfp, 3)            # MONO
            lib.lame_set_VBR(gfp, 4)             # vbr_default (mtrh)
            lib.lame_set_VBR_q(gfp, quality)
            lib.lame_set_bWriteVbrTag(gfp, 1)
            if lib.lame_init_params(gfp) < 0:
                raise RuntimeError("lame_init_params failed")

            pcm = np.ascontiguousarray(pcm, dtype=np.int16)
            chunk = 65536
            buf_size = int(1.25 * chunk) + 7200
            buf = (ctypes.c_uint8 * buf_size)()
            with open(path, "wb") as f:
                for i in range(0, len(pcm), chunk):
                    part = pcm[i:i + chunk]
                    ptr = part.ctypes.data_as(ctypes.c_void_p)
                    n = lib.lame_encode_buffer(gfp, ptr, ptr, len(part), buf, buf_size)
                    if n < 0:
                        raise RuntimeError(f"lame_encode_buffer failed ({n})")
                    f.write(bytes(buf[:n]))
                n = lib.lame_encode_flush(gfp, buf, buf_size)
                f.write(bytes(buf[:max(n, 0)]))
                # Replace the placeholder first frame with the real VBR tag so
                # players show the correct duration.
                n = lib.lame_get_lametag_frame(gfp, buf, buf_size)
                if 0 < n <= buf_size:
                    f.seek(0)
                    f.write(bytes(buf[:n]))
        finally:
            lib.lame_close(gfp)


# --------------------------------------------------------------------------
# Recording / post-processing
# --------------------------------------------------------------------------
class PostProcessor(threading.Thread):
    """Encodes finished WAVs to MP3 and optionally uploads them (in background)."""

    def __init__(self, args, overview=None, uploader=None):
        super().__init__(daemon=True)
        self.args = args
        self.overview = overview
        self.uploader = uploader
        self.jobs = queue.Queue()
        Mp3Encoder.lib()  # fail early if libmp3lame is missing

    def submit(self, wav_path, mp3_path, pages):
        self.jobs.put(lambda: self.process(wav_path, mp3_path, pages))

    def call(self, fn):
        """Run fn in this thread, after the jobs queued before it."""
        self.jobs.put(fn)

    def stop(self):
        self.jobs.put(None)
        self.join()

    def run(self):
        while True:
            job = self.jobs.get()
            if job is None:
                return
            try:
                job()
            except Exception:
                log.exception("post-processing failed")

    def filter_audio(self, pcm: np.ndarray, rate: int) -> np.ndarray:
        a = self.args
        x = pcm.astype(np.float64) / 32768.0
        if a.highpass > 0:   # removes CTCSS tones
            x = sps.sosfiltfilt(sps.butter(6, a.highpass, "highpass", fs=rate,
                                           output="sos"), x)
        if a.deemph > 0:     # 6 dB/octave de-emphasis, time constant in us
            alpha = 1 - np.exp(-1 / (rate * a.deemph * 1e-6))
            x = sps.lfilter([alpha], [1, alpha - 1], x)
            x *= 4.0         # make up for the level lost in the voice band
        if a.lowpass > 0:
            x = sps.sosfiltfilt(sps.butter(6, a.lowpass, "lowpass", fs=rate,
                                           output="sos"), x)
        peak = np.max(np.abs(x)) if len(x) else 0
        if a.normalize and peak > 0:
            x *= 0.89 / peak                       # -1 dBFS
        return (np.clip(x, -1, 1) * 32767).astype(np.int16)

    def process(self, wav_path, mp3_path, pages):
        a = self.args
        with wave.open(wav_path, "rb") as w:
            rate = w.getframerate()
            pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
        # Encode under a temporary name so pages never list a half-written file.
        part = os.path.join(os.path.dirname(mp3_path),
                            "." + os.path.basename(mp3_path) + ".part")
        Mp3Encoder.encode(self.filter_audio(pcm, rate), rate, a.mp3_quality, part)
        os.replace(part, mp3_path)
        if not a.keep_wav:
            os.remove(wav_path)
        log.info("encoded %s (%.1f kB)", mp3_path, os.path.getsize(mp3_path) / 1024)

        day = os.path.basename(os.path.dirname(mp3_path))
        pages.update(day)
        if self.overview:
            self.overview.update()
        if self.uploader:
            self.uploader.notify(pages, day, mp3_path)


class Uploader(threading.Thread):
    """Mirrors the output directory to a server, in the background.

    rsync (preferred): every trigger runs one rsync of the whole output tree
      over ssh. Only new or changed files are sent, missing directories are
      created, and anything missed during an outage is caught up by the next
      successful run - including at startup. --delay-updates puts all files in
      place at the end, so pages never reference an MP3 that is not there yet.
    scp (fallback, or if rsync is missing locally or on the server): uploads
      the files of each new recording; failed ones stay queued and are retried.

    New recordings arriving during an upload are coalesced into one follow-up
    run. Failed uploads are retried after 1 min, backing off to 10 min.
    """

    RETRY_MIN, RETRY_MAX = 60, 600

    def __init__(self, args):
        super().__init__(daemon=True)
        self.args = args
        self.method = "rsync" if args.rsync else "scp"
        self.dest = args.rsync or args.scp
        self.pending = []            # (pages, day, mp3_path) not yet uploaded
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self.retry = self.RETRY_MIN
        # rsync: sync once at startup to catch up on anything missed earlier.
        self.dirty = self.method == "rsync"
        if self.dirty:
            self.wake.set()

    def notify(self, pages, day, mp3_path):
        with self.lock:
            self.pending.append((pages, day, mp3_path))
            self.dirty = True
        self.wake.set()

    def stop(self):
        """Make a last upload attempt (bounded in time), then end the thread."""
        self.stopping.set()
        self.wake.set()
        self.join()

    def run(self):
        next_retry = None
        while True:
            timeout = None if next_retry is None else max(0.0, next_retry - time.monotonic())
            self.wake.wait(timeout)
            self.wake.clear()
            final = self.stopping.is_set()
            with self.lock:
                dirty = self.dirty
            if dirty:
                if self.sync(final):
                    next_retry, self.retry = None, self.RETRY_MIN
                elif final:
                    with self.lock:
                        left = len(self.pending)
                    log.warning("upload incomplete at shutdown (%d recording(s) pending)%s",
                                left, "; the next rsync run will catch up"
                                if self.method == "rsync" else "")
                else:
                    log.warning("upload failed, retrying in %d s", self.retry)
                    next_retry = time.monotonic() + self.retry
                    self.retry = min(self.retry * 2, self.RETRY_MAX)
            if final:
                return

    def sync(self, final):
        timeout = 45 if final else 600
        with self.lock:
            self.dirty = False
            n = len(self.pending)
        if self.method == "rsync":
            ok = self.rsync(timeout)
            if ok is not None:
                with self.lock:
                    if ok:
                        del self.pending[:n]
                    else:
                        self.dirty = True
                return ok
            self.method = "scp"
            log.warning("rsync is not available, falling back to scp uploads")
        return self.scp_pending(timeout)

    # -- rsync -------------------------------------------------------------
    def rsync(self, timeout):
        """True/False for success/failure, None if rsync is not installed."""
        ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
        ssh += shlex.split(self.args.ssh_opts)
        cmd = ["rsync", "-rt", "--chmod=D755,F644", "--delay-updates", "--timeout=60",
               "--exclude=.*", "--exclude=*.tmp", "--out-format=%n",
               "-e", shlex.join(ssh), self.args.outdir.rstrip("/") + "/", self.dest]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError:
            return None
        except subprocess.TimeoutExpired:
            log.error("rsync timed out after %d s", timeout)
            return False
        err = r.stderr.strip()
        if r.returncode != 0:
            # Remote shells report a missing rsync as "command not found"
            # (bash) or "rsync: not found" (dash).
            if r.returncode == 127 or "not found" in err:
                log.error("rsync failed: %s", err.splitlines()[0] if err else r.returncode)
                return None
            log.error("rsync failed (%d): %s", r.returncode, err)
            return False
        files = [l for l in r.stdout.splitlines() if l and not l.endswith("/")]
        log.info("rsync: %d file(s) uploaded to %s", len(files), self.dest)
        return True

    # -- scp ---------------------------------------------------------------
    def scp_opts(self):
        if self.args.scp_opts:
            return shlex.split(self.args.scp_opts)
        # Fallback from rsync: reuse the ssh options; scp spells the port -P.
        opts = shlex.split(self.args.ssh_opts)
        return ["-P" if o == "-p" else o for o in opts]

    def scp(self, sources, dest, timeout):
        cmd = ["scp", "-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
        cmd += self.scp_opts() + sources + [dest]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError:
            return False, "scp is not installed"
        except subprocess.TimeoutExpired:
            return False, f"timed out after {timeout} s"
        if r.returncode != 0:
            log.debug("scp %s -> %s failed: %s", sources, dest, r.stderr.strip())
        return r.returncode == 0, r.stderr.strip()

    def scp_pending(self, timeout):
        with self.lock:
            items = list(self.pending)
        for item in items:
            if not self.scp_upload(*item, timeout):
                with self.lock:
                    self.dirty = True
                return False
            with self.lock:
                self.pending.remove(item)
        return True

    def scp_upload(self, pages, day, mp3_path, timeout):
        """Upload one new MP3 plus the pages it changed."""
        dest = self.dest
        base = dest if dest.endswith(":") else dest.rstrip("/") + "/"
        root = self.args.outdir
        # Remote prefix of this channel: "" (single channel) or "LABEL/".
        rel = os.path.relpath(pages.outdir, root)
        prefix = "" if rel == "." else rel.replace(os.sep, "/") + "/"
        day_dir = os.path.join(pages.outdir, day)
        files = [mp3_path, os.path.join(day_dir, "index.html")]
        ok, _ = self.scp(files, f"{base}{prefix}{day}/", timeout)
        if not ok:
            # The day directory probably does not exist remotely yet. scp cannot
            # create directories, but "scp -r" of an empty tree does; then retry.
            with tempfile.TemporaryDirectory() as tmp:
                os.makedirs(os.path.join(tmp, prefix, day))
                top = (prefix + day).split("/")[0]
                ok, err = self.scp(["-r", os.path.join(tmp, top)], base, timeout)
            if ok:
                ok, err = self.scp(files, f"{base}{prefix}{day}/", timeout)
            if not ok:
                log.error("scp upload failed: %s", err)
                return False
            # New day: the previous day's page gained a "next day" link.
            days = pages.days()
            i = days.index(day)
            if i > 0:
                self.scp([os.path.join(pages.outdir, days[i - 1], "index.html")],
                         f"{base}{prefix}{days[i - 1]}/", timeout)
        ok, err = self.scp([os.path.join(pages.outdir, "index.html")],
                           f"{base}{prefix}", timeout)
        if ok and prefix:   # the overview of all channels
            ok, err = self.scp([os.path.join(root, "index.html")], base, timeout)
        if not ok:
            log.error("scp of overview page failed: %s", err)
            return False
        log.info("scp: uploaded %s to %s%s%s/", os.path.basename(mp3_path), base,
                 prefix, day)
        return True


class Recorder:
    def __init__(self, args, post: PostProcessor, pages, name):
        self.args = args
        self.post = post
        self.pages = pages
        self.name = name
        self.wav = None
        self.wav_path = None
        self.start_time = None
        self.frames = 0
        self.preroll = collections.deque(
            maxlen=max(1, int(args.preroll / 1000 / BLOCK_SEC)))
        self.tmpdir = args.tmpdir or tempfile.gettempdir()
        os.makedirs(pages.outdir, exist_ok=True)

    @property
    def active(self):
        return self.wav is not None

    def feed(self, raw: bytes, busy: bool):
        if busy and not self.active:
            self.open()
        if self.active:
            self.wav.writeframes(raw)
            self.frames += len(raw) // 2
            if not busy:
                self.close()
            elif self.frames / AUDIO_RATE >= self.args.max_duration:
                log.warning("%s: max duration reached, splitting recording", self.name)
                self.close()
        else:
            self.preroll.append(raw)

    def open(self):
        self.start_time = dt.datetime.now()
        fd, self.wav_path = tempfile.mkstemp(prefix="rfmon_", suffix=".wav",
                                             dir=self.tmpdir)
        os.close(fd)
        self.wav = wave.open(self.wav_path, "wb")
        self.wav.setnchannels(1)
        self.wav.setsampwidth(2)
        self.wav.setframerate(AUDIO_RATE)
        self.frames = 0
        for chunk in self.preroll:
            self.wav.writeframes(chunk)
            self.frames += len(chunk) // 2
        self.preroll.clear()
        log.info("%s: activity detected - recording to %s", self.name, self.wav_path)

    def close(self):
        self.wav.close()
        self.wav = None
        duration = self.frames / AUDIO_RATE
        # The hang time at the end is just noise after the carrier dropped;
        # don't count it towards the minimum duration.
        effective = duration - self.args.hang / 1000 - self.args.preroll / 1000
        if effective < self.args.min_duration:
            log.info("%s: discarding short burst (%.1f s)", self.name, max(effective, 0))
            os.remove(self.wav_path)
            return
        day_dir = os.path.join(self.pages.outdir, f"{self.start_time:%Y_%m_%d}")
        os.makedirs(day_dir, exist_ok=True)
        mp3_path = os.path.join(day_dir, f"track_{self.start_time:%Y%m%d_%H%M%S}.mp3")
        log.info("%s: transmission ended after %.1f s", self.name, duration)
        self.post.submit(self.wav_path, mp3_path, self.pages)


# --------------------------------------------------------------------------
# HTML pages
# --------------------------------------------------------------------------
DAY_RE = re.compile(r"^\d{4}_\d{2}_\d{2}$")
TRACK_RE = re.compile(r"^track_(\d{8})_(\d{2})(\d{2})(\d{2})\.mp3$")
MPEG1_L3_KBPS = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
MPEG2_L3_KBPS = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
MPEG_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}


def mp3_duration(path: str) -> float:
    """Duration of an MP3 from its Xing/Info header (fallback: first frame's bitrate)."""
    try:
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            head = f.read(10)
            start = 0
            if head[:3] == b"ID3" and len(head) == 10:
                start = 10 + ((head[6] & 0x7F) << 21 | (head[7] & 0x7F) << 14 |
                              (head[8] & 0x7F) << 7 | (head[9] & 0x7F))
            f.seek(start)
            head = f.read(8192)
    except OSError:
        return 0.0
    pos = 0
    while pos + 4 <= len(head):
        if head[pos] == 0xFF and (head[pos + 1] & 0xE0) == 0xE0:
            b1, b2, b3 = head[pos + 1:pos + 4]
            ver, layer = (b1 >> 3) & 3, (b1 >> 1) & 3
            bri, sri = b2 >> 4, (b2 >> 2) & 3
            if layer == 1 and ver != 1 and sri != 3 and bri not in (0, 15):
                break
        pos += 1
    else:
        return 0.0
    mono = (b3 >> 6) == 3
    rate = MPEG_RATES[ver][sri]
    spf = 1152 if ver == 3 else 576
    side = (17 if mono else 32) if ver == 3 else (9 if mono else 17)
    x = pos + 4 + side
    if head[x:x + 4] in (b"Xing", b"Info") and len(head) >= x + 12:
        flags = int.from_bytes(head[x + 4:x + 8], "big")
        if flags & 1:
            return int.from_bytes(head[x + 8:x + 12], "big") * spf / rate
    kbps = (MPEG1_L3_KBPS if ver == 3 else MPEG2_L3_KBPS)[bri]
    return (size - start - pos) * 8 / (kbps * 1000)


def write_atomic(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def script_json(obj):
    """JSON that is safe to embed inside a <script> element."""
    return json.dumps(obj, separators=(",", ":")).replace("<", "\\u003c")


PAGE_CSS = """
:root{--bg:#fafafa;--fg:#1d1d1f;--muted:#6e6e73;--bar:#e6e6ea;--tick:rgba(0,0,0,.10);
--tick2:rgba(0,0,0,.22);--seg:#2f6fdb;--seg-hover:#1a4fae;--play:#e8590c;--card:#fff;--line:#dcdce0}
@media (prefers-color-scheme:dark){:root{--bg:#161618;--fg:#ececef;--muted:#9a9aa2;--bar:#2a2a2e;
--tick:rgba(255,255,255,.08);--tick2:rgba(255,255,255,.2);--seg:#5b9bff;--seg-hover:#8db8ff;
--play:#ff8a3d;--card:#1f1f22;--line:#333338}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1100px;margin:0 auto;padding:20px 24px 60px}
a{color:var(--seg)}
h1{font-size:1.5rem;margin:.2rem 0}
nav{display:flex;gap:18px;font-size:.9rem}
.meta{color:var(--muted);margin:.2rem 0 1rem;font-variant-numeric:tabular-nums}
.bar{position:relative;background:var(--bar);border-radius:4px;overflow:hidden}
.seg{position:absolute;top:0;bottom:0;min-width:3px;padding:0;border:0;border-radius:2px;
background:var(--seg);cursor:pointer}
.seg:hover,.seg:focus-visible{background:var(--seg-hover);outline:none}
.playing,.playing:hover{background:var(--play)!important}
.now{position:absolute;top:-2px;bottom:-2px;width:2px;background:var(--play);opacity:.7;pointer-events:none}
.scale{position:relative;height:18px;font-size:.72rem;color:var(--muted);font-variant-numeric:tabular-nums}
.scale span{position:absolute;transform:translateX(-50%)}
.scale span:first-child{transform:none}.scale span:last-child{transform:translateX(-100%)}
"""

DAY_TEMPLATE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>__CSS__
.player{position:sticky;top:0;z-index:5;background:var(--bg);padding:10px 0;
border-bottom:1px solid var(--line);margin-bottom:16px;display:flex;align-items:center;gap:16px;flex-wrap:wrap}
.player audio{flex:1;min-width:260px;height:36px}
#nowplaying{min-width:230px;font-variant-numeric:tabular-nums}
#daybar{height:44px;background-image:repeating-linear-gradient(to right,var(--tick2) 0 1px,transparent 1px calc(100%/24))}
h2{font-size:1rem;margin:28px 0 8px}
.hour{display:grid;grid-template-columns:52px 1fr 110px;align-items:center;gap:10px;margin:3px 0}
.hour .label,.hour .info{font-size:.82rem;color:var(--muted);font-variant-numeric:tabular-nums}
.hour .info{text-align:right}
.hour .bar{height:24px;background-image:repeating-linear-gradient(to right,var(--tick) 0 1px,transparent 1px 25%)}
.hour.empty .bar{opacity:.55}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums;font-size:.9rem}
td,th{padding:4px 10px;text-align:left;border-bottom:1px solid var(--line)}
th{color:var(--muted);font-weight:500}
tr[data-i]{cursor:pointer}tr[data-i]:hover{background:var(--bar)}
tr.playing,tr.playing:hover{background:transparent!important;color:var(--play);font-weight:600}
</style></head><body><main>
<nav id="nav"><a href="../index.html">&larr; All days</a></nav>
<h1 id="h1"></h1>
<p class="meta" id="meta"></p>
<div class="player"><span id="nowplaying">Click a transmission to play it.</span>
<audio id="audio" controls preload="none"></audio></div>
<div class="scale" id="dayscale"></div>
<div class="bar" id="daybar"></div>
<h2>By hour</h2>
<div id="hours"></div>
<h2>All transmissions</h2>
<table><thead><tr><th>Start</th><th>Duration</th><th>File</th></tr></thead><tbody id="list"></tbody></table>
</main>
<script>
const D = __DATA__;
const $ = s => document.querySelector(s);
const pad = n => String(n).padStart(2, "0");
const hms = s => `${pad(Math.floor(s / 3600))}:${pad(Math.floor(s % 3600 / 60))}:${pad(Math.floor(s % 60))}`;
const dur = s => { s = Math.round(s); return s >= 60 ? `${Math.floor(s / 60)}:${pad(s % 60)} min` : `${s} s`; };
const audio = $("#audio");
let cur = -1;

const date = new Date(D.date + "T00:00:00");
$("#h1").textContent = `${D.title} \\u2013 ${date.toLocaleDateString(undefined, {weekday: "long", year: "numeric", month: "long", day: "numeric"})}`;
const total = D.tracks.reduce((a, t) => a + t[1], 0);
$("#meta").textContent = `${D.tracks.length} transmission${D.tracks.length === 1 ? "" : "s"} \\u00b7 ${dur(total)} total \\u00b7 updated ${D.generated}`;
if (D.prev) { const a = document.createElement("a"); a.href = `../${D.prev}/index.html`; a.textContent = `\\u2039 ${D.prev.replaceAll("_", "-")}`; $("#nav").append(a); }
if (D.next) { const a = document.createElement("a"); a.href = `../${D.next}/index.html`; a.textContent = `${D.next.replaceAll("_", "-")} \\u203a`; $("#nav").append(a); }

for (let h = 0; h <= 24; h += 3) {
  const s = document.createElement("span"); s.style.left = `${h / 24 * 100}%`; s.textContent = `${pad(h)}:00`; $("#dayscale").append(s);
}

function addSeg(bar, i, a, b, origin, span) {
  const [s, d] = D.tracks[i];
  const el = document.createElement("button");
  el.type = "button"; el.className = "seg"; el.dataset.i = i;
  el.style.left = `${(a - origin) / span * 100}%`;
  el.style.width = `${(b - a) / span * 100}%`;
  el.title = `${hms(s)} \\u00b7 ${dur(d)}`;
  el.setAttribute("aria-label", `Play transmission at ${hms(s)}, ${dur(d)}`);
  el.addEventListener("click", () => toggle(i));
  bar.append(el);
}

D.tracks.forEach(([s, d], i) => addSeg($("#daybar"), i, s, Math.min(s + d, 86400), 0, 86400));

for (let h = 0; h < 24; h++) {
  const h0 = h * 3600, h1 = h0 + 3600;
  const row = document.createElement("div"); row.className = "hour";
  const bar = document.createElement("div"); bar.className = "bar"; bar.dataset.hour = h;
  let n = 0, secs = 0;
  D.tracks.forEach(([s, d], i) => {
    const a = Math.max(s, h0), b = Math.min(s + d, h1);
    if (b > a || (s >= h0 && s < h1)) { addSeg(bar, i, a, Math.max(b, a), h0, 3600); if (s >= h0 && s < h1) n++; secs += Math.max(0, b - a); }
  });
  if (!n && !secs) row.classList.add("empty");
  const label = document.createElement("span"); label.className = "label"; label.textContent = `${pad(h)}:00`;
  const info = document.createElement("span"); info.className = "info"; info.textContent = n ? `${n} \\u00b7 ${dur(secs)}` : "";
  row.append(label, bar, info); $("#hours").append(row);
}

D.tracks.forEach(([s, d, f], i) => {
  const tr = document.createElement("tr"); tr.dataset.i = i;
  tr.innerHTML = `<td>${hms(s)}</td><td>${dur(d)}</td><td><a href="${f}"></a></td>`;
  tr.querySelector("a").textContent = f;
  tr.querySelector("a").addEventListener("click", e => e.preventDefault());
  tr.addEventListener("click", () => toggle(i));
  $("#list").append(tr);
});

function mark() {
  document.querySelectorAll(".playing").forEach(e => e.classList.remove("playing"));
  document.querySelectorAll(`[data-i="${cur}"]`).forEach(e => e.classList.add("playing"));
  const [s, d] = D.tracks[cur];
  $("#nowplaying").textContent = `\\u25b6 ${hms(s)} \\u00b7 ${dur(d)}`;
}

function toggle(i) {
  if (i === cur) { audio.paused ? audio.play() : audio.pause(); return; }
  cur = i;                        // switching src stops the previous track
  audio.src = D.tracks[i][2];
  audio.play();
  mark();
}

// Today: show the current time and pick up new recordings while idle.
const today = new Date(); today.setHours(0, 0, 0, 0);
if (date.getTime() === today.getTime()) {
  const lines = [];
  const place = () => {
    const n = new Date(), s = n.getHours() * 3600 + n.getMinutes() * 60 + n.getSeconds();
    lines.forEach(l => l.remove()); lines.length = 0;
    const add = (bar, pct) => { const l = document.createElement("div"); l.className = "now"; l.style.left = `${pct}%`; bar.append(l); lines.push(l); };
    add($("#daybar"), s / 864);
    add(document.querySelector(`[data-hour="${n.getHours()}"]`), (s % 3600) / 36);
  };
  place(); setInterval(place, 30000);
  setInterval(() => { if (audio.paused || audio.ended) location.reload(); }, 60000);
}
</script></body></html>
"""

INDEX_TEMPLATE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>__CSS__
.day{display:grid;grid-template-columns:230px 1fr 150px;align-items:center;gap:14px;
padding:8px 10px;border-radius:6px;color:inherit;text-decoration:none}
.day:hover{background:var(--card)}
.day .date{font-weight:600}.day .date small{display:block;font-weight:400;color:var(--muted)}
.day .bar{height:22px;background-image:repeating-linear-gradient(to right,var(--tick) 0 1px,transparent 1px calc(100%/24))}
.day .seg{pointer-events:none;min-width:2px}
.day .info{text-align:right;color:var(--muted);font-size:.85rem;font-variant-numeric:tabular-nums}
.head{display:grid;grid-template-columns:230px 1fr 150px;gap:14px;padding:0 10px}
</style></head><body><main>
<nav id="nav"></nav>
<h1 id="h1"></h1>
<p class="meta" id="meta"></p>
<div class="head"><span></span><div class="scale" id="scale"></div><span></span></div>
<div id="days"></div>
</main>
<script>
const D = __DATA__;
const $ = s => document.querySelector(s);
const pad = n => String(n).padStart(2, "0");
const dur = s => { s = Math.round(s); const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60);
  return h ? `${h} h ${pad(m)} min` : m ? `${m}:${pad(s % 60)} min` : `${s} s`; };
if (D.up) { const a = document.createElement("a"); a.href = "../index.html"; a.textContent = "\u2190 All channels"; $("#nav").append(a); }
$("#h1").textContent = D.title;
const count = D.days.reduce((a, d) => a + d.count, 0);
$("#meta").textContent = `${D.days.length} day${D.days.length === 1 ? "" : "s"} \\u00b7 ${count} transmissions \\u00b7 updated ${D.generated}`;
for (let h = 0; h <= 24; h += 3) {
  const s = document.createElement("span"); s.style.left = `${h / 24 * 100}%`; s.textContent = `${pad(h)}:00`; $("#scale").append(s);
}
for (const d of D.days) {
  const a = document.createElement("a"); a.className = "day"; a.href = `${d.dir}/index.html`;
  const date = new Date(d.dir.replaceAll("_", "-") + "T00:00:00");
  const t = document.createElement("span"); t.className = "date";
  t.textContent = d.dir.replaceAll("_", "-");
  const wd = document.createElement("small"); wd.textContent = date.toLocaleDateString(undefined, {weekday: "long"}); t.append(wd);
  const bar = document.createElement("div"); bar.className = "bar";
  for (const [s, e] of d.spans) {
    const g = document.createElement("div"); g.className = "seg";
    g.style.left = `${s / 864}%`; g.style.width = `${(e - s) / 864}%`; bar.append(g);
  }
  const info = document.createElement("span"); info.className = "info";
  info.textContent = `${d.count} \\u00b7 ${dur(d.total)}`;
  a.title = `${d.count} transmissions, ${dur(d.total)}`;
  a.append(t, bar, info); $("#days").append(a);
}
setInterval(() => location.reload(), 60000);
</script></body></html>
"""


OVERVIEW_TEMPLATE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>__CSS__
.ch{display:grid;grid-template-columns:230px 1fr 150px;align-items:center;gap:14px;
padding:8px 10px;border-radius:6px}
.ch:hover{background:var(--card)}
.ch .name a{font-weight:600;text-decoration:none;color:inherit}
.ch .name small{display:block;color:var(--muted);font-variant-numeric:tabular-nums}
.ch .bar{height:28px;background-image:repeating-linear-gradient(to right,var(--tick) 0 1px,transparent 1px calc(100%/24))}
.ch .seg{pointer-events:none;min-width:2px}
.ch .info{text-align:right;color:var(--muted);font-size:.85rem;font-variant-numeric:tabular-nums}
.head{display:grid;grid-template-columns:230px 1fr 150px;gap:14px;padding:0 10px}
</style></head><body><main>
<h1 id="h1"></h1>
<p class="meta" id="meta"></p>
<div class="head"><span></span><div class="scale" id="scale"></div><span></span></div>
<div id="chans"></div>
</main>
<script>
const D = __DATA__;
const $ = s => document.querySelector(s);
const pad = n => String(n).padStart(2, "0");
const hm = s => `${pad(Math.floor(s / 3600))}:${pad(Math.floor(s % 3600 / 60))}`;
const dur = s => { s = Math.round(s); const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60);
  return h ? `${h} h ${pad(m)} min` : m ? `${m}:${pad(s % 60)} min` : `${s} s`; };
$("#h1").textContent = D.title;
const date = new Date(D.date.replaceAll("_", "-") + "T00:00:00");
$("#meta").textContent = `${date.toLocaleDateString(undefined, {weekday: "long", year: "numeric", month: "long", day: "numeric"})} \u00b7 updated ${D.generated}`;
for (let h = 0; h <= 24; h += 3) {
  const s = document.createElement("span"); s.style.left = `${h / 24 * 100}%`; s.textContent = `${pad(h)}:00`; $("#scale").append(s);
}
for (const c of D.channels) {
  const row = document.createElement("div"); row.className = "ch";
  const name = document.createElement("span"); name.className = "name";
  const a = document.createElement("a"); a.href = `${c.dir}/index.html`; a.textContent = c.label; name.append(a);
  const sm = document.createElement("small");
  sm.textContent = c.freq + (c.last ? ` \u00b7 last ${c.last[0] === D.date ? hm(c.last[1]) : c.last[0].replaceAll("_", "-")}` : "");
  name.append(sm);
  // Today's bar links to today's day page when there is one.
  const bar = document.createElement(c.count ? "a" : "div"); bar.className = "bar";
  if (c.count) { bar.href = `${c.dir}/${D.date}/index.html`; bar.title = `${c.label} today: ${c.count} transmissions, ${dur(c.total)}`; }
  for (const [s, e] of c.spans) {
    const g = document.createElement("div"); g.className = "seg";
    g.style.left = `${s / 864}%`; g.style.width = `${(e - s) / 864}%`; bar.append(g);
  }
  const info = document.createElement("span"); info.className = "info";
  info.textContent = c.count ? `${c.count} \u00b7 ${dur(c.total)}` : "\u2013";
  row.append(name, bar, info); $("#chans").append(row);
}
setInterval(() => location.reload(), 60000);
</script></body></html>
"""


def merge_spans(tracks):
    """[start, end] seconds of the day, nearby transmissions merged (light overview bars)."""
    spans = []
    for s, d, _ in tracks:
        e = min(s + max(d, 1), 86400)
        if spans and s - spans[-1][1] < 60:
            spans[-1][1] = max(spans[-1][1], e)
        else:
            spans.append([s, e])
    return spans


class Pages:
    """Generates <outdir>/index.html and <outdir>/YYYY_MM_DD/index.html."""

    def __init__(self, outdir, title, up=False):
        self.outdir = outdir
        self.title = title
        self.up = up          # link to an overview of all channels in the parent dir
        self.lock = threading.Lock()

    def days(self):
        try:
            return sorted(d for d in os.listdir(self.outdir) if DAY_RE.match(d)
                          and os.path.isdir(os.path.join(self.outdir, d)))
        except FileNotFoundError:
            return []

    def scan_day(self, day):
        tracks = []
        day_dir = os.path.join(self.outdir, day)
        for name in sorted(os.listdir(day_dir)):
            m = TRACK_RE.match(name)
            if not m:
                continue
            start = int(m[2]) * 3600 + int(m[3]) * 60 + int(m[4])
            tracks.append([start, round(mp3_duration(os.path.join(day_dir, name)), 1),
                           name])
        return tracks

    @staticmethod
    def now():
        return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def write_day(self, day, days):
        tracks = self.scan_day(day)
        i = days.index(day)
        data = {"title": self.title, "date": day.replace("_", "-"),
                "prev": days[i - 1] if i > 0 else None,
                "next": days[i + 1] if i + 1 < len(days) else None,
                "generated": self.now(), "tracks": tracks}
        day_dir = os.path.join(self.outdir, day)
        write_atomic(os.path.join(day_dir, "day.json"), json.dumps(data))
        page = (DAY_TEMPLATE.replace("__CSS__", PAGE_CSS)
                .replace("__TITLE__", html.escape(f"{self.title} – {data['date']}"))
                .replace("__DATA__", script_json(data)))
        write_atomic(os.path.join(day_dir, "index.html"), page)
        return data

    def load_day(self, day, days):
        try:
            with open(os.path.join(self.outdir, day, "day.json"), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return self.write_day(day, days)

    def write_index(self, days):
        entries = []
        for day in reversed(days):
            data = self.load_day(day, days)
            tracks = data["tracks"]
            if not tracks:
                continue
            entries.append({"dir": day, "count": len(tracks),
                            "total": round(sum(t[1] for t in tracks), 1),
                            "spans": merge_spans(tracks)})
        data = {"title": self.title, "generated": self.now(), "days": entries,
                "up": self.up}
        page = (INDEX_TEMPLATE.replace("__CSS__", PAGE_CSS)
                .replace("__TITLE__", html.escape(self.title))
                .replace("__DATA__", script_json(data)))
        os.makedirs(self.outdir, exist_ok=True)
        write_atomic(os.path.join(self.outdir, "index.html"), page)

    def regenerate_all(self):
        with self.lock:
            days = self.days()
            for day in days:
                self.write_day(day, days)
            self.write_index(days)
            log.info("generated pages for %d day(s) in %s", len(days),
                     os.path.abspath(self.outdir))

    def update(self, day):
        """Called after a new MP3 was stored in <outdir>/<day>/."""
        with self.lock:
            days = self.days()
            self.write_day(day, days)
            i = days.index(day)
            if i > 0:   # the previous day's "next" link may have changed
                self.write_day(days[i - 1], days)
            self.write_index(days)

    def summary(self, today):
        """Today's activity and the time of the last transmission (for Overview)."""
        with self.lock:
            days = self.days()
            tracks, last = [], None
            for day in reversed(days):
                t = self.load_day(day, days)["tracks"]
                if day == today:
                    tracks = t
                if t:
                    last = [day, t[-1][0]]
                    break
        return {"count": len(tracks), "total": round(sum(t[1] for t in tracks), 1),
                "spans": merge_spans(tracks), "last": last}


class Overview:
    """<outdir>/index.html with today's activity of every channel (several channels)."""

    def __init__(self, outdir, title, channels):
        self.outdir = outdir
        self.title = title
        self.channels = channels
        self.lock = threading.Lock()

    def update(self):
        today = dt.date.today().strftime("%Y_%m_%d")
        chans = []
        for ch in self.channels:
            entry = {"label": ch.label, "freq": f"{ch.freq / 1e6:.4f} MHz",
                     "dir": os.path.basename(ch.pages.outdir)}
            entry.update(ch.pages.summary(today))
            chans.append(entry)
        data = {"title": self.title, "date": today, "generated": Pages.now(),
                "channels": chans}
        page = (OVERVIEW_TEMPLATE.replace("__CSS__", PAGE_CSS)
                .replace("__TITLE__", html.escape(self.title))
                .replace("__DATA__", script_json(data)))
        with self.lock:
            os.makedirs(self.outdir, exist_ok=True)
            write_atomic(os.path.join(self.outdir, "index.html"), page)


# --------------------------------------------------------------------------
# Channels and tuning
# --------------------------------------------------------------------------
class Channel:
    """One monitored frequency: receiver, squelch, recorder and pages."""

    def __init__(self, freq, label, pages):
        self.freq = freq
        self.label = label
        self.pages = pages
        self.rx = self.squelch = self.rec = None
        self.pending = np.zeros(0, dtype=np.float32)
        self.learned_logged = False

    @property
    def name(self):
        return self.label or f"{self.freq / 1e6:.4f} MHz"

    def start(self, args, post):
        self.squelch = NoiseSquelch(args.margin, args.threshold, args.open_ms,
                                    args.hang, args.learn)
        self.rec = Recorder(args, post, self.pages, self.name)

    def tune(self, centre):
        """(Re)create the receiver for a freshly opened SDR tuned to centre."""
        self.rx = FmReceiver(self.freq - centre)
        self.pending = np.zeros(0, dtype=np.float32)

    def process(self, iq):
        self.pending = np.concatenate((self.pending, self.rx(iq)))
        while len(self.pending) >= BLOCK:
            block, self.pending = self.pending[:BLOCK], self.pending[BLOCK:]
            busy = self.squelch.update(block)
            raw = (np.clip(block, -1, 1) * 32767).astype("<i2").tobytes()
            self.rec.feed(raw, busy)
        sq = self.squelch
        if not self.learned_logged and sq.threshold is not None:
            self.learned_logged = True
            if sq.fixed_threshold is None:
                log.info("%s: idle noise %.1f dB, auto threshold %.1f dB",
                         self.name, sq.idle_level, sq.threshold)
            else:
                log.info("%s: fixed threshold %.1f dB", self.name, sq.threshold)


def choose_centre(freqs):
    """Tuner frequency for which every channel is clear of the DC spike
    (DC_GUARD), of the mirror images of the other channels (IMAGE_SEP; the
    RTL-SDR's I/Q imbalance mirrors a signal at +x Hz to -x Hz) and within
    MAX_OFFSET. Returns the candidate closest to the middle, or None."""
    lo, hi = min(freqs), max(freqs)

    def ok(c):
        if any(abs(f - c) < DC_GUARD or abs(f - c) > MAX_OFFSET for f in freqs):
            return False
        return all(abs(a + b - 2 * c) >= IMAGE_SEP
                   for i, a in enumerate(freqs) for b in freqs[i + 1:])

    mid = int(round((lo + hi) / 2, -3))
    for k in range(MAX_OFFSET // 1000 + 1):
        for c in (mid - k * 1000, mid + k * 1000):
            if ok(c):
                return c
    return None


# --------------------------------------------------------------------------
def parse_freq(s: str) -> int:
    s = s.strip().lower().replace(",", ".")
    mult = 1
    for suffix, m in (("g", 1e9), ("m", 1e6), ("k", 1e3)):
        if s.endswith(suffix):
            s, mult = s[:-1], m
            break
    val = float(s) * mult
    if val < 1e6:  # bare numbers like 145.7875 are taken as MHz
        val *= 1e6
    return int(round(val))


LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def parse_channel(s: str):
    """FREQ or FREQ:LABEL, e.g. 145.7875M:DB0WA -> (145787500, "DB0WA")."""
    freq, _, label = s.partition(":")
    try:
        return parse_freq(freq), label.strip() or None
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid frequency: {freq!r}")


def setup_channels(args, p):
    """Channels from the -f options; returns (channels, overview or None)."""
    specs = args.freq or [(parse_freq("145.7875M"), None)]
    freqs = [f for f, _ in specs]
    if len(set(freqs)) != len(freqs):
        p.error("the same frequency is given twice")
    if len(specs) == 1:
        # One channel: the classic layout directly in --outdir.
        freq, label = specs[0]
        label = label or args.label
        freq_txt = f"{freq / 1e6:.4f} MHz"
        pages = Pages(args.outdir, f"{label} ({freq_txt})" if label else freq_txt)
        return [Channel(freq, label, pages)], None

    channels = []
    for freq, label in specs:
        label = label or f"{freq / 1e6:.4f}".rstrip("0").rstrip(".")
        if not LABEL_RE.match(label):
            p.error(f"label {label!r}: use letters, digits, '.', '_' and '-' only "
                    "(it is also the directory name)")
        if label.lower() in (c.label.lower() for c in channels):
            p.error(f"label {label!r} is used twice")
        pages = Pages(os.path.join(args.outdir, label),
                      f"{label} ({freq / 1e6:.4f} MHz)", up=True)
        channels.append(Channel(freq, label, pages))
    channels.sort(key=lambda c: c.freq)
    overview = Overview(args.outdir, args.label or "RF monitor", channels)
    return channels, overview


def main():
    p = argparse.ArgumentParser(
        description="Monitor a frequency with an RTL-SDR and record activity as MP3.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("-f", "--freq", type=parse_channel, action="append", metavar="FREQ[:LABEL]",
                   help="channel to monitor, e.g. 145.7875M or 145.7875M:DB0WA; repeat "
                        "for several channels within ~760 kHz (default: 145.7875M, "
                        "DB0WA 2m output)")
    p.add_argument("-g", "--gain", type=float, default=40.0, help="tuner gain in dB")
    p.add_argument("--auto-gain", action="store_true", help="use tuner AGC")
    p.add_argument("-p", "--ppm", type=int, default=0, help="frequency correction")
    p.add_argument("-d", "--device", type=int, default=0, help="RTL-SDR device index")
    p.add_argument("-o", "--outdir", default="recordings", help="directory for MP3s and HTML pages")
    p.add_argument("--tmpdir", default=None, help="directory for temporary WAVs")
    p.add_argument("--label", default=None,
                   help="station name shown on the pages, e.g. DB0WA (several "
                        "channels: title of the overview page)")
    p.add_argument("--html-only", action="store_true",
                   help="only regenerate the HTML pages and exit (no SDR needed)")

    g = p.add_argument_group("detection")
    g.add_argument("--margin", type=float, default=10.0,
                   help="dB of noise quieting below idle level that counts as activity")
    g.add_argument("--threshold", type=float, default=None,
                   help="fixed absolute HF noise threshold in dB (disables auto-learning)")
    g.add_argument("--learn", type=float, default=300,
                   help="seconds of history for learning the idle noise level")
    g.add_argument("--open-ms", type=float, default=150,
                   help="channel must be quiet this long before recording starts")
    g.add_argument("--hang", type=float, default=1500,
                   help="ms of noise after which a recording is closed")
    g.add_argument("--preroll", type=float, default=300,
                   help="ms of audio kept from before the detection")
    g.add_argument("--min-duration", type=float, default=1.0,
                   help="discard transmissions shorter than this (s)")
    g.add_argument("--max-duration", type=float, default=1800,
                   help="split recordings longer than this (s)")
    g.add_argument("--levels", action="store_true",
                   help="print live noise levels (for tuning)")

    e = p.add_argument_group("audio / encoding / upload")
    e.add_argument("-q", "--mp3-quality", type=int, default=6, choices=range(10),
                   help="LAME VBR quality, 0=best .. 9=smallest")
    e.add_argument("--highpass", type=int, default=300,
                   help="high-pass in Hz to remove CTCSS tones (0=off)")
    e.add_argument("--lowpass", type=int, default=3400, help="low-pass in Hz (0=off)")
    e.add_argument("--deemph", type=float, default=750,
                   help="de-emphasis time constant in us (0=off)")
    e.add_argument("--normalize", action="store_true", help="normalize peak to -1 dBFS")
    e.add_argument("--keep-wav", action="store_true", help="keep the temporary WAV")
    up = e.add_mutually_exclusive_group()
    up.add_argument("--rsync", metavar="USER@HOST:PATH",
                    help="mirror the output directory with rsync over ssh "
                         "(falls back to scp if rsync is missing)")
    up.add_argument("--scp", metavar="USER@HOST:PATH",
                    help="upload each new MP3 and the updated pages with scp")
    e.add_argument("--ssh-opts", default="",
                   help='extra ssh options for rsync, e.g. "-p 2222 -i ~/.ssh/id_rf"')
    e.add_argument("--scp-opts", default="",
                   help='extra scp options, e.g. "-P 2222 -i ~/.ssh/id_rf" '
                        "(if empty: derived from --ssh-opts)")
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    args = p.parse_args()
    if args.auto_gain:
        args.gain = None

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())

    channels, overview = setup_channels(args, p)
    if len(channels) > 1:
        centre = choose_centre([c.freq for c in channels])
        if centre is None:
            p.error("the channels do not fit into one RTL-SDR capture (they must lie "
                    f"within {2 * MAX_OFFSET / 1e3:.0f} kHz, and no "
                    "channel may sit on another one's mirror image)")
    else:
        centre = channels[0].freq + 120000   # off-centre, away from the DC spike

    for ch in channels:
        ch.pages.regenerate_all()
    if overview:
        overview.update()
    if args.html_only:
        return

    uploader = None
    if args.rsync or args.scp:
        uploader = Uploader(args)
        uploader.start()
    post = PostProcessor(args, overview, uploader)
    post.start()
    for ch in channels:
        ch.start(args, post)
        log.info("monitoring %s%s, output -> %s", f"{ch.label}: " if ch.label else "",
                 f"{ch.freq / 1e6:.4f} MHz", os.path.abspath(ch.pages.outdir))
    if len(channels) > 1:
        log.info("tuner centre %.4f MHz (channel offsets %s kHz)", centre / 1e6,
                 ", ".join(f"{(c.freq - centre) / 1e3:+.1f}" for c in channels))

    last_print = 0.0
    today = dt.date.today()
    sdr = None

    def close_recordings():
        for ch in channels:
            if ch.rec.active:
                ch.rec.close()

    try:
        while not stop.is_set():
            if sdr is None:
                try:
                    sdr = RtlSdr(args.device, centre, args.gain, args.ppm)
                    for ch in channels:
                        ch.tune(centre)
                except RuntimeError as e:
                    log.error("%s - retrying in 5 s", e)
                    stop.wait(5)
                    continue
            try:
                iq = sdr.read()
            except queue.Empty:
                continue
            except RuntimeError as e:
                log.error("SDR %s - reopening in 5 s", e)
                close_recordings()
                sdr.close()
                sdr = None
                stop.wait(5)
                continue

            for ch in channels:
                ch.process(iq)

            if overview and dt.date.today() != today:   # new day: empty bars
                today = dt.date.today()
                post.call(overview.update)

            if args.levels and time.monotonic() - last_print > 0.5:
                last_print = time.monotonic()
                if len(channels) == 1:
                    sq = channels[0].squelch
                    thr = sq.threshold
                    line = (f"noise {sq.level:6.1f} dB  threshold "
                            f"{'learning' if thr is None else f'{thr:6.1f} dB'}  "
                            f"{'BUSY' if sq.busy else 'idle'}")
                else:
                    parts = []
                    for ch in channels:
                        sq = ch.squelch
                        thr = sq.threshold
                        parts.append(f"{ch.label} {sq.level:5.1f}/"
                                     f"{'learn' if thr is None else f'{thr:5.1f}'} "
                                     f"{'BUSY' if sq.busy else 'idle'}")
                    line = " | ".join(parts)
                print(f"\r{line}   ", end="", file=sys.stderr, flush=True)
    finally:
        if args.levels:
            print(file=sys.stderr)
        log.info("shutting down")
        if sdr is not None:
            close_recordings()
            sdr.close()
        post.stop()          # finish encoding first, so the last upload includes it
        if uploader:
            uploader.stop()


if __name__ == "__main__":
    main()
