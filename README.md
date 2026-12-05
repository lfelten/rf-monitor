# rf-monitor

Monitors analog FM (NFM) channels with an RTL-SDR USB stick and records every
transmission as an MP3 file. It is made for listening in on amateur radio
repeaters. The default setting is **DB0WA** (Aachen, 2 m output 145.7875 MHz),
but it works on any NFM channel.

- **Several repeaters with one stick**: all channels within about 760 kHz of
  each other (for example the whole 2 m repeater band) are monitored and
  recorded at the same time. See [Several repeaters](#several-repeaters-on-one-stick).

- **Activity detection** works the way a radio's noise squelch does, so there's no
  threshold to set by hand.
- **Recording**: a transmission is saved as a WAV file while it lasts, and the WAV
  is encoded to a mono MP3 (VBR) as soon as it ends.
- **HTML pages**: one page per day with a 24 h timeline. Click any transmission to
  play it in the browser. An overview page lists all days.
- **Optional upload**: recordings and pages are mirrored to a server with `rsync`
  over SSH, or with `scp` if the server has no rsync.
- **No external programs** except `rsync`/`scp` for the upload. The SDR
  (`librtlsdr`) and the MP3 encoder (`libmp3lame`) are used directly as libraries,
  and all signal processing is done in numpy/scipy.

## How it works

```
RTL-SDR (960 kS/s I/Q)
  → for each channel: shift to 0 Hz, decimate to 48 kHz, 7 kHz channel filter
  → FM discriminator → 24 kHz audio
  → noise-squelch detector ──busy──► temporary WAV
                                       │ transmission ended
                                       ▼
          high-pass 300 Hz (CTCSS) · de-emphasis · low-pass 3.4 kHz
                                       ▼
          recordings/YYYY_MM_DD/track_YYYYMMDD_HHMMSS.mp3
                                       ▼
          HTML pages regenerated → optional upload (rsync, or scp)
```

**Activity detection.** With no carrier on the channel, an FM demodulator puts out
loud, broadband noise. When a station transmits, that noise drops sharply
("quieting"). Speech stays below about 3 kHz, so the script measures the noise in
the 4.5–7 kHz band. It learns the idle noise level by itself, as the loudest level
seen during the last 5 minutes. It counts the channel as busy once the noise is
10 dB (`--margin`) below that level. A recording ends after 1.5 s of noise
(`--hang`), and it includes 300 ms from before the detection, so the start of a
transmission isn't cut off.

## Output

```
recordings/
├── index.html                          overview: one row and 24 h bar per day
└── 2026_12_05/
    ├── index.html                      day page: 24 h bar, 24 hour bars, list
    ├── day.json                        cached track list (used by the overview)
    ├── track_20261205_125938.mp3
    └── track_20261205_130000.mp3
```

With several channels, each one gets this layout in its own folder
(`recordings/DB0WA/…`), and `recordings/index.html` shows today's activity of all
channels, one row each.

The pages are regenerated at startup and after every new recording. Open
`recordings/index.html` in a browser, either directly from disk or through a web
server.

- **Playing:** click a transmission on the timeline or in the list to play it.
  Clicking another one stops the first. Clicking the same one again pauses it.
- **Today's page** shows a "now" line, and reloads every minute while nothing is
  playing, so new recordings show up by themselves.
- **Size:** a 13 s transmission is about 50 kB.

---

## Installation

The steps are the same on Debian, Ubuntu and Raspberry Pi OS. Any RTL2832U-based
stick works, for example a Nooelec NESDR or an RTL-SDR Blog V3/V4.

### 1. Packages

```bash
sudo apt update
sudo apt install python3 python3-numpy python3-scipy librtlsdr0 libmp3lame0 \
                 rtl-sdr openssh-client rsync
```

| Package | Needed for |
|---|---|
| `python3`, `python3-numpy`, `python3-scipy` | the script and its signal processing |
| `librtlsdr0` | access to the SDR stick (also installs the udev rule for group `plugdev`) |
| `libmp3lame0` | MP3 encoding |
| `rtl-sdr` | optional: `rtl_test` for checking the stick and measuring frequency error |
| `openssh-client`, `rsync` | optional: upload to a server (rsync is also needed on the server) |

No pip packages or virtual environment are needed.

### 2. Keep the DVB-T driver away from the stick

By default, Linux claims RTL2832U sticks for DVB-T TV reception. Blacklist that
driver so the SDR library can use the stick:

```bash
sudo tee /etc/modprobe.d/blacklist-rtlsdr.conf >/dev/null <<'EOF'
blacklist dvb_usb_rtl28xxu
blacklist rtl2832
blacklist rtl2832_sdr
EOF
sudo modprobe -r dvb_usb_rtl28xxu rtl2832_sdr rtl2832 2>/dev/null || true
```

Then unplug the stick and plug it back in.

### 3. Permissions

The udev rule from `librtlsdr0` gives the group `plugdev` access to the stick. If
you want to run the script as your own user, add yourself to that group, then log
out and back in:

```bash
sudo usermod -aG plugdev "$USER"
```

### 4. Test the stick

```bash
rtl_test -t
```

The output should list the device and its tuner, for example `Found Rafael Micro
R820T tuner`. A single `PLL not locked!` message at startup is normal.

### 5. Install the script

```bash
sudo mkdir -p /opt/rf-monitor
sudo cp rf_monitor.py README.md /opt/rf-monitor/
sudo chmod 755 /opt/rf-monitor/rf_monitor.py
```

### 6. First run

```bash
/opt/rf-monitor/rf_monitor.py --label DB0WA -o ~/recordings --levels
```

`--levels` shows the live noise level, the learned threshold and whether the
channel counts as busy. When a station transmits, the noise value should drop well
below the threshold and the status should change to `BUSY`. Press Ctrl+C to stop.
A recording in progress is still finished and saved.

---

## Run as a service

The included `rf-monitor.service` runs the script at boot under a dedicated system
user `rfmon`. It stores everything in `/var/lib/rf-monitor/recordings`.

```bash
# dedicated user, allowed to use the SDR stick
sudo useradd --system --home-dir /var/lib/rf-monitor --shell /usr/sbin/nologin \
             --groups plugdev rfmon

# install and start the unit
sudo cp rf-monitor.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now rf-monitor.service
```

Change the frequency, label or other options in the `ExecStart=` line of
`/etc/systemd/system/rf-monitor.service`. Then run `sudo systemctl daemon-reload`
and `sudo systemctl restart rf-monitor`.

```bash
systemctl status rf-monitor          # state
journalctl -u rf-monitor -f          # live log
sudo systemctl stop rf-monitor       # stop (current recording is saved)
```

Only one program can use the stick at a time. Stop the service before running
`rtl_test` or the script by hand.

### Upload to a server

There are two upload methods. Both run over SSH.

**`--rsync user@server:/srv/rf/` (recommended)** mirrors the whole `recordings`
folder to the server.

- **What's sent:** after each recording, one rsync run sends only the files that
  are new or changed. Missing day folders are created automatically.
- **Catching up:** the script also runs rsync once at startup. Anything missed
  while the server or network was down is sent with the next successful run.
- **Consistent pages:** all files are put in place together at the end of a run,
  so the pages on the server never list an MP3 that isn't there yet.
- **Bursts:** if several recordings finish during an upload, they're sent together
  in one follow-up run.
- **Never deletes** anything on the server.
- **Needs rsync on both sides:** `sudo apt install rsync` on the server too.

**`--scp user@server:/srv/rf/`** is for servers without rsync. It uploads each new
MP3 together with the pages it changed. Uploads that fail stay queued and are
retried, but only while the script keeps running; they're lost if it's restarted.

**Common to both:**

- **Retries:** a failed upload is retried after 1 minute, then with growing waits
  up to 10 minutes.
- **Automatic fallback:** if `--rsync` is given but rsync is missing locally or on
  the server, the script logs a warning and switches to scp.
- **At shutdown:** the script makes one last upload attempt, for at most 45 s.

SSH runs in batch mode. It needs a key without a passphrase, and the server must
already be in `known_hosts`. To set that up for the service user:

```bash
sudo -u rfmon mkdir -p -m 700 /var/lib/rf-monitor/.ssh
sudo -u rfmon ssh-keygen -t ed25519 -N "" -f /var/lib/rf-monitor/.ssh/id_ed25519
sudo -u rfmon ssh-copy-id -i /var/lib/rf-monitor/.ssh/id_ed25519.pub user@server
sudo -u rfmon ssh user@server true      # accept the host key once
```

Then switch to the commented `--rsync user@server:/srv/rf/` variant of `ExecStart=`
in the unit file. If the destination folder doesn't exist yet, rsync creates it,
but not its parent folders. For a non-standard SSH port or key, use `--ssh-opts`:

```bash
--rsync user@server:/srv/rf/ --ssh-opts "-p 2222 -i /var/lib/rf-monitor/.ssh/id_rf"
```

The scp fallback reuses these options and turns `-p` into scp's `-P`
automatically. With `--scp`, use `--scp-opts "-P 2222"` instead.

### Viewing the pages from another computer

The pages are static files, so any web server can serve them. Point its document
root at `/var/lib/rf-monitor/recordings`. For a quick look on the local network:

```bash
cd /var/lib/rf-monitor/recordings && python3 -m http.server 8080
```

Then open `http://<hostname>:8080/` in a browser.

---

## Several repeaters on one stick

The stick receives 960 kHz of spectrum at once. Give `-f` once per channel, as
`FREQ:LABEL`:

```bash
./rf_monitor.py -o recordings \
    -f 145.7875M:DB0WA -f 145.725M:PI3ZLB -f 145.775M:ON0LB -f 145.65M:ON0LG
```

- **Independent channels:** each channel has its own demodulator, squelch
  (with its own learned noise level) and recordings. Transmissions on different
  repeaters at the same time are recorded separately.
- **Folders:** the label is the folder name (`recordings/PI3ZLB/…`), so use
  letters, digits, `.`, `_` and `-` only. Without a label, the frequency is used.
  `--label` sets the title of the overview page.
- **Tuning:** the script places the tuner so that no channel sits on the stick's
  DC spike (at least 50 kHz away) or on another channel's mirror image. RTL-SDR
  sticks mirror a strong signal at +x kHz from the centre to −x kHz, only 25–40 dB
  weaker. The chosen centre is logged at startup. For the four repeaters above it
  is 145.600 MHz, with the channels at +50 … +187.5 kHz.
- **Range:** all channels must fit within about 760 kHz. That covers the whole 2 m
  repeater band (145.575–145.7875 MHz), but not the 70 cm repeater band, and not
  2 m and 70 cm together. For that, use a second stick and a second instance with
  `-d 1` and a different `-o`.
- **Shared gain:** all channels share the tuner gain. A very strong nearby
  repeater can overload the stick and make weak ones harder to hear. If
  recordings on a weak channel get noisy while a strong one is active, lower
  `--gain`.
- **CPU:** each channel needs about 3 % of one core on a desktop x86 CPU at full
  clock speed. At light load the CPU clocks down, so `top` can show two to three
  times as much; that is normal.
- `--levels` prints one entry per channel: `LABEL level/threshold state`.

Moving from one channel to several changes the folder layout. Recordings already
in `recordings/` are not moved. To keep them under the new overview, move the day
folders into the channel's folder (e.g. `recordings/DB0WA/`), then run once with
`--html-only` and the same `-f` options.

---

## Raspberry Pi notes

- **OS:** use **Raspberry Pi OS (64-bit)**, Lite is enough. The installation steps
  above are the same.
- **CPU load:** the receiver needs about 3 % of one core per channel on a desktop
  x86 CPU at full clock speed. A **Raspberry Pi 4 or 5** should manage one channel easily, and
  several probably too. A Pi 3 will probably work.
  The Pi Zero and Pi 1 are not recommended. This was not measured on a Pi, so
  check the load with `top` after starting the script. If the script logs
  `processing too slow, dropping samples`, the Pi can't keep up.
- **Power:** use the official power supply. SDR sticks draw a fair amount of power
  and run warm. If the stick keeps disconnecting, use a powered USB hub. A short
  USB extension cable also keeps the stick away from the Pi's own interference.
- **SD card:** recordings are small (roughly 4 kB per second of traffic). The
  temporary WAV is written to `/tmp`. Raspberry Pi OS has no RAM disk there by
  default; `--tmpdir /dev/shm` keeps it in RAM and spares the SD card.

---

## Usage

```bash
./rf_monitor.py -f 145.7875M --label DB0WA -o recordings
./rf_monitor.py -f 438.6M -p 35 --label "70cm test"      # other channel, with ppm correction
./rf_monitor.py -f 145.7875M:DB0WA -f 145.725M:PI3ZLB     # several channels at once
./rf_monitor.py --levels                                  # tune detection
./rf_monitor.py --html-only -o recordings                 # only rebuild the pages, no SDR needed
./rf_monitor.py --rsync user@server:/srv/rf/ --ssh-opts "-p 2222"
./rf_monitor.py --scp user@server:/srv/rf/ --scp-opts "-P 2222"   # server without rsync
```

### Options

| Option | Default | Description |
|---|---|---|
| `-f, --freq` | `145.7875M` | Channel as `FREQ` or `FREQ:LABEL` (`145.7875M`, `438600k` or `145.7875` = MHz). Repeat for several channels |
| `-g, --gain` | `40` | Tuner gain in dB (nearest supported value is used) |
| `--auto-gain` | off | Use the tuner's AGC instead |
| `-p, --ppm` | `0` | Frequency correction of the stick |
| `-d, --device` | `0` | RTL-SDR device index |
| `-o, --outdir` | `recordings` | Directory for MP3s and HTML pages |
| `--tmpdir` | system temp | Directory for temporary WAVs |
| `--label` | – | Station name shown on the pages (several channels: title of the overview page) |
| `--html-only` | off | Regenerate the pages and exit |
| `-v, --verbose` | off | Debug logging |
| **Detection** | | |
| `--margin` | `10` | dB below the idle noise level that counts as activity |
| `--threshold` | auto | Fixed absolute noise threshold in dB (disables auto-learning) |
| `--learn` | `300` | Seconds of history for learning the idle noise level |
| `--open-ms` | `150` | Channel must be busy this long before recording starts |
| `--hang` | `1500` | ms of noise after which a recording ends |
| `--preroll` | `300` | ms of audio kept from before the detection |
| `--min-duration` | `1.0` | Discard transmissions shorter than this (s) |
| `--max-duration` | `1800` | Split recordings longer than this (s) |
| `--levels` | off | Print live noise level, threshold and state |
| **Audio / upload** | | |
| `-q, --mp3-quality` | `6` | LAME VBR quality, 0 = best … 9 = smallest |
| `--highpass` | `300` | High-pass in Hz, removes CTCSS tones (0 = off) |
| `--lowpass` | `3400` | Low-pass in Hz (0 = off) |
| `--deemph` | `750` | De-emphasis time constant in µs (0 = off) |
| `--normalize` | off | Normalize the peak level to −1 dBFS |
| `--keep-wav` | off | Keep the temporary WAV files |
| `--rsync` | – | `user@host:/path/` to mirror the output folder to (scp fallback if rsync is missing) |
| `--scp` | – | `user@host:/path/` to upload new MP3s and pages to (instead of `--rsync`) |
| `--ssh-opts` | – | Extra ssh options for rsync, e.g. `"-p 2222 -i key"` |
| `--scp-opts` | from `--ssh-opts` | Extra scp options, e.g. `"-P 2222 -i key"` |

---

## Tuning and troubleshooting

| Symptom | What to do |
|---|---|
| Weak stations are not recorded | Lower `--margin` (e.g. 6–8), or raise `--gain` |
| Recordings of pure noise | Raise `--margin`. Check with `--levels` whether the idle noise is stable |
| Overs from different stations end up in one file | The repeater keeps its carrier between overs; lower `--hang` helps only if the carrier actually drops |
| Distorted or "wobbly" audio | The stick's frequency is off: measure it with `rtl_test -p` and set `-p <ppm>` |
| Audio sounds muffled or harsh | Try `--deemph 0` or `--deemph 300` |
| `cannot open RTL-SDR device 0 (busy?)` | Another program uses the stick, or the DVB-T driver is loaded (see step 2) |
| `processing too slow, dropping samples` | The CPU is too slow. On a Pi, stop other load or use a faster model |
| `the channels do not fit into one RTL-SDR capture` | The channels are more than ~760 kHz apart. Use a second stick |
| A weak channel gets noisy while a strong one is active | The strong signal overloads the stick: lower `--gain` |
| `rsync failed` / `scp upload failed` | Test with `ssh -o BatchMode=yes user@server true` as the same user |
| `rsync is not available, falling back to scp` | Install `rsync` locally and on the server |

## Limitations

- Analog FM only. Digital modes such as DMR, D-STAR or C4FM can't be decoded.
- All channels of one stick must lie within about 760 kHz.
- The timestamps use the local clock of the computer, so keep its time in sync
  with NTP.

## License

Copyright (C) 2026 Lothar Felten <lothar.felten@gmail.com>

GNU General Public License v3.0 or later. See [LICENSE](LICENSE).
