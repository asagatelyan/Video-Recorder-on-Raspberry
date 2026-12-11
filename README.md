# Video Recorder on Raspberry Pi

A two-camera motion recorder for a Raspberry Pi 5. It keeps the last 10 minutes
of both Meraki camera streams in RAM and, when Meraki reports motion, saves a
clip of the event to a USB drive and sends a Telegram notification with the
snapshot and links to the video.

Nothing is recorded to disk continuously. Only event clips are written to USB.

## Why I built this

I wanted a simple video surveillance setup with Meraki cameras and a
Raspberry Pi that keeps the video on a USB drive attached to the Pi, instead
of the cameras' built-in storage or Meraki cloud storage.

- **The cameras do the motion detection.** Meraki's built-in motion detection
  triggers the recordings, so the Pi doesn't have to analyse full video all
  the time.
- **Video streams straight from the cameras to the Pi over RTSP.** The Pi
  copies the streams as they are, without re-encoding, which uses very little
  CPU.
- **Telegram notifications.** Each motion alert sends the camera's snapshot to
  a Telegram chat, with links to the video.
- **Continuous recording to RAM, not flash.** Both streams are recorded all the
  time to a RAM disk that holds the last 10 minutes. Video is written to the
  USB flash drive only after the Meraki Dashboard sends a motion alert, which
  saves the drive's limited write cycles.
- **Local motion detection to find the end of the motion.** The Meraki
  Dashboard sends no "motion ended" alert. So the Pi compares keyframes from
  the recorded stream itself, and the clip keeps going until there has been no
  motion for 60 seconds.

## How it works

```mermaid
flowchart LR
    cams[Meraki cameras<br/>NV13, NV-23] -- RTSP --> rec[recorder<br/>10 min RAM buffer]
    meraki[Meraki cloud] -- motion webhook --> ngrok --> hook[webhook<br/>Flask, port 5001]
    hook -- photo + links --> tg[Telegram]
    hook -- event.json --> usb[(USB archive)]
    rec -- segments --> arch[archiver]
    arch -- clips --> usb
    arch -- "clip ready" edit --> tg
    usb --> viewer[viewer<br/>LAN, port 8080]
```

1. **Recorder** copies each camera's RTSP stream with FFmpeg (no re-encoding)
   into short MPEG-TS segments in `/run/surveillance-buffer`, a tmpfs. Segments
   older than 600 s are deleted.
2. **Webhook** receives Meraki motion alerts through ngrok, checks the shared
   secret, and groups alerts from both cameras into one event. It sends a
   Telegram photo with a link to the Meraki app at the event time and a link to
   the local viewer.
3. **Archiver** waits until the event window has been recorded, then joins the
   segments into an MP4 per camera that triggered the event (10 s before the
   first alert, 60 s after the motion ends). It also checks keyframes for
   motion itself, so a clip keeps going while motion continues. Meraki sends no
   "motion ended" alert. Long motion is split into parts of up to 15 minutes.
   When a clip is ready, the archiver edits the original Telegram message to
   add "The clip is ready".
4. **Viewer** is a small password-protected web page on the home network that
   lists recent events and plays the clips. It works on iPhone Safari.

The event time comes from Meraki's `occurredAt` field, not from when the
webhook arrives. Webhooks usually arrive 1 to 2 minutes late, which is why the
RAM buffer holds 10 minutes.

The archiver also manages storage: it deletes events older than 90 days and
deletes the oldest events when free space drops below 20 GB. It sends Telegram
warnings when a camera stops producing video, the USB drive is missing, or the
RAM buffer is nearly full.

## Hardware and environment

- Raspberry Pi 5 (8 GB), Debian 13 (Trixie), ARM64, hostname `videorecorder`,
  user `alik`
- Two Meraki cameras with one RTSP stream each (NV13 and NV-23, configured as
  `nv13` and `nm23` in code)
- USB drive mounted at `/mnt/camera-storage` (ext4)
- FFmpeg, Python 3.11+ (uses `tomllib`), Flask and gunicorn in
  `~/surveillance/webhook/.venv`
- An ngrok tunnel exposing only port 5001, and a Telegram bot

## Repository layout

| Path | Installed on the Pi as | Purpose |
|---|---|---|
| `pi/surveillance/recorder/recorder.py` | `~/surveillance/recorder/` | RTSP to RAM buffer |
| `pi/surveillance/webhook/app.py` | `~/surveillance/webhook/` | Meraki webhook and Telegram alert |
| `pi/surveillance/archive/events.py` | `~/surveillance/archive/` | Shared event, settings and Telegram logic |
| `pi/surveillance/archive/archiver.py` | `~/surveillance/archive/` | Clip extraction, motion check, storage cleanup, health warnings |
| `pi/surveillance/archive/viewer.py` | `~/surveillance/archive/` | LAN viewer |
| `pi/surveillance/archive/settings.toml` | `~/surveillance/archive/` | Clip, motion and storage settings |
| `pi/surveillance/archive/set_viewer_password.py` | `~/surveillance/archive/` | Set or change the viewer password |
| `pi/surveillance/archive/check_motion.py` | `~/surveillance/archive/` | Measure motion scores on the live buffer (changes nothing) |
| `pi/surveillance/archive/motion_report.py` | `~/surveillance/archive/` | 24-hour tuning report, sent to Telegram |
| `pi/systemd/*.service`, `*.timer` | `/etc/systemd/system/` | systemd units |
| `pi/systemd/journald-50-surveillance.conf` | `/etc/systemd/journald.conf.d/50-surveillance.conf` | Caps the journal at 200 MB |
| `pi/deploy.sh`, `pi/rollback.sh` | (run on the Mac) | Deploy and roll back |
| `surveillance_recorder_progress.md` | | Detailed project log, decisions and test results |

## Services

| Service | Purpose |
|---|---|
| `surveillance-recorder` | Two-camera RAM recorder |
| `surveillance-webhook` | Meraki webhook and Telegram, on `127.0.0.1:5001` |
| `surveillance-archiver` | Clip extraction, motion check, storage and health monitoring |
| `surveillance-viewer` | LAN viewer on port 8080 (not exposed through ngrok) |
| `surveillance-report.timer` | Runs the motion tuning report |
| `ngrok` | Public tunnel to port 5001 only |

```bash
systemctl status surveillance-recorder surveillance-webhook surveillance-archiver surveillance-viewer ngrok
journalctl -u surveillance-archiver -f
```

## Secrets (not in git)

These files live only on the Pi and are listed in `.gitignore`:

| File | Contents |
|---|---|
| `~/surveillance/webhook/telegram_config.json` | `{"bot_token": "...", "chat_id": "..."}` |
| `~/surveillance/webhook/.webhook_secret` | Shared secret configured in the Meraki webhook |
| `~/surveillance/archive/.viewer_auth.json` | Viewer password (salted scrypt hash) |
| `~/surveillance/archive/.viewer_session_key` | Key that signs viewer login cookies |

Set or change the viewer password (this signs out all devices):

```bash
~/surveillance/webhook/.venv/bin/python ~/surveillance/archive/set_viewer_password.py
```

## Settings

Edit `~/surveillance/archive/settings.toml` on the Pi. Changes are picked up
within a few seconds without a restart. If the file is invalid, the previous
values stay in use and a Telegram warning is sent.

| Setting | Meaning |
|---|---|
| `[clip] pre_seconds` | Video kept before the first alert |
| `[clip] post_seconds` | Video kept after the motion ends |
| `[clip] max_minutes` | Longest single clip part |
| `[clip] max_parts` | Most parts per recording |
| `[motion] mode` | `off` = Meraki alerts only, `log` = measure only, `on` = extend clips while motion continues |
| `[motion] ignore_above_percent` | Larger changes count as lighting changes, not motion |
| `[motion.<camera>] changed_percent` | Share of the picture that must change; lower is more sensitive, `100` turns Pi motion off for that camera |
| `[motion.<camera>] pixel_delta` | Brightness change that counts as a changed pixel |
| `[motion.<camera>] next_parts` | Whether this camera continues into a next part after `max_minutes` |
| `[storage] retain_days` | Event retention in days |
| `[storage] min_free_gb` | Oldest events are deleted below this free space |

`deploy.sh` never overwrites an existing `settings.toml` on the Pi, so the copy
in this repo is the default for new installs only.

The archiver logs one motion score per analysed segment to
`/mnt/camera-storage/motion-log/YYYY-MM-DD.csv` (kept 14 days). Use it, or
`motion_report.py --print`, to tune `changed_percent` per camera.

## Archive layout

```text
/mnt/camera-storage/events/YYYY/MM/DD/<YYYYMMDD-HHMMSS>/
    event.json   nv13.mp4   nm23.mp4
```

An event folder only contains clips for the cameras that triggered it. A
two-camera event of about 2 minutes is roughly 60 MB.

## Deploy

Run from the Mac. The script uses SSH key `~/.ssh/example_ssh_key` and host
`username@raspberry.local` (override with `PI_KEY` and `PI_HOST`), and needs
temporary passwordless sudo on the Pi.

```bash
pi/deploy.sh --check   # preflight, compile, test motion check on live segments; changes nothing
pi/deploy.sh           # also back up, install, restart the services and verify
pi/rollback.sh backup-<stamp>   # restore a backup made by deploy.sh
```

Temporary sudo for the deploy, run by the user on the Pi:

```bash
echo 'alik ALL=(ALL) NOPASSWD: ALL' | sudo tee /etc/sudoers.d/90-alik-agent >/dev/null \
  && sudo chmod 440 /etc/sudoers.d/90-alik-agent && sudo visudo -c
# remove it afterwards
sudo rm /etc/sudoers.d/90-alik-agent
```

`deploy.sh` installs the archive and webhook code. The recorder and systemd
units are installed by hand: copy the file, run `sudo systemctl daemon-reload`
if a unit changed, and restart the service.

## Known limitations

- Meraki webhooks are occasionally more than 10 minutes late. That footage has
  already left the RAM buffer, so the event is saved as partial or failed.
- The cameras accept only one RTSP client each, so nothing else (such as
  Frigate) can record alongside the recorder.
- The viewer uses plain HTTP on the home network.
