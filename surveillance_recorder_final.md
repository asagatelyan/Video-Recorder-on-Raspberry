# Raspberry Pi Motion Recorder — Final Design

**State as of:** 2026-11-15
**Host:** `videorecorder` (`raspberry.local`), user `alik`
**Code:** this repository, folder `pi/` (mirrors `/home/alik/surveillance` and `/etc/systemd/system` on the Pi)

This document describes only the system as it runs now: why it is built this way, how it works with all current timers and settings, and how to build and maintain it. The full history of the project is in `surveillance_recorder_progress.md`.

---

## 1. What the system does

Two Meraki cameras watch the property. When a camera detects motion:

1. **Telegram** immediately gets a message with the Meraki snapshot and two links:
   - **Meraki app (camera)**: opens the Meraki iOS app on that camera at the event time. Works from anywhere.
   - **Local video (home)**: opens the saved clip on the Pi's own web page. Works on the home network.
2. **The Pi saves a video clip** to its USB drive. The clip runs from 10 s before the motion until 60 s after the motion has ended, as judged by the Pi's own motion check.
3. When the clip is saved, the same Telegram message gets an extra line, for example **"The clip is ready: 4 min 20 s"**.

The Pi also looks after itself. It deletes old clips before the drive fills, and it sends a Telegram warning if a camera stops recording, the USB drive disappears or space runs low.

---

## 2. Why it is built this way

| Decision | Reason |
|---|---|
| **Meraki camera motion detection is the trigger** | It already works well and sends a snapshot. No extra detection software is needed on the Pi to start an event. |
| **The Pi records continuously into RAM, not to the USB drive** | Video before the motion (10 s) and late Meraki alerts (median 80 s late) both require recent footage to still exist when the alert arrives. Keeping it in RAM avoids constant writes that would wear out the USB flash drive. Only event clips are written to USB. |
| **FFmpeg stream copy, no re-encoding** | Very low CPU use and original quality. Each camera allows only one stream, and the Pi takes it. |
| **The Pi's own motion check extends clips** | Meraki sends no "motion ended" message and no further alerts while motion continues, so clips based on alerts alone stopped 60 s after the first alert. The Pi compares one picture every 3–4 s and keeps the clip open while it sees motion. |
| **Only one picture per segment is decoded** | The Pi 5 has no H.264 hardware decoder. Decoding the full 4K stream would take more than one CPU core; decoding only keyframes takes about 5 % of the Pi. |
| **Segments are copied to USB while the event runs** | A clip can be longer than the 10-minute RAM buffer (up to 3 × 15 min). |
| **Maximum 15 min per clip, maximum 3 parts** | Long activity is kept, but a camera with a busy picture can't record all night. NV-23 has a busy picture, so it stops at 15 min. |
| **Only the camera(s) that detected motion are saved** | Saves space; both are saved only when both detected motion. |
| **Small LAN-only web page on the Pi** | Simple playback on phone or laptop at home, protected by a login. Not reachable from the internet. |
| **Meraki app link via `dashboard.meraki.com`** | Tested on iOS: only this host opens the Meraki app. The shard host in Meraki's `deviceUrl` (`n311.dashboard.meraki.com`) opens the website instead. |
| **Settings file instead of code constants** | Timers and sensitivity can be changed without code changes or restarts. |
| **Everything runs as systemd services** | Automatic start after power loss, restart on crash, logs in the journal. |

---

## 3. How it works

```mermaid
flowchart LR
  subgraph Cameras
    NV13[NV13 4K]
    NV23[NV-23 2.7K]
  end
  NV13 -- RTSP --> REC[Recorder: RAM buffer, 10 min]
  NV23 -- RTSP --> REC
  NV13 -. motion alert .-> MERAKI[Meraki cloud]
  NV23 -. motion alert .-> MERAKI
  MERAKI -- webhook --> NGROK[ngrok tunnel] --> WH[Webhook app]
  WH -- photo + links --> TG[Telegram]
  WH -- registers event --> USB[(USB archive)]
  REC --> ARCH[Archiver: motion check, copy, join]
  ARCH --> USB
  ARCH -- "The clip is ready" --> TG
  USB --> VIEW[Viewer web page :8080]
```

### Step by step

1. **Recorder** (`surveillance-recorder`). FFmpeg copies each camera's stream into short MPEG-TS files ("segments") in RAM, in `/run/surveillance-buffer/<camera>/`. Files are named by UTC start time, for example `nv13-20261115T140824Z.ts`. A new segment starts at each keyframe: about every 2.93 s on NV13 and 4 s on NV-23. Segments older than 10 min are deleted.
2. **Meraki alert.** Meraki sends a webhook through the ngrok tunnel to the webhook app on `127.0.0.1:5001`.
3. **Webhook** (`surveillance-webhook`):
   1. It checks the shared secret and ignores anything that isn't a motion alert.
   2. It registers the alert as an event on the USB drive. A repeat of the same alert, or the same camera within 5 s, is a duplicate: it is counted, but no second Telegram message is sent.
   3. An alert joins an event that is still open if it occurred within 60 s after the event's last motion, or up to 70 s before its first alert, and the event stays within 15 min.
   4. It sends the Telegram photo with the two links, or a text message if the snapshot can't be downloaded, and stores the Telegram message ID so the message can be edited later.
4. **Archiver** (`surveillance-archiver`), every 5 s:
   1. **Motion check.** For each new segment it decodes the first picture, scaled to 320×180 grayscale, and compares it with the previous segment's picture. It ignores an overall brightness shift and counts the pixels that changed by more than `pixel_delta`. If at least `changed_percent` of the picture changed, it counts as motion. If `ignore_above_percent` or more changed, it counts as a lighting change, not motion. Every result is written to the motion log.
   2. **Extend open events.** Motion on a camera of an open event moves the clip end to that motion time + 60 s.
   3. **Copy segments.** Finished segments of open events are copied to the event folder on USB.
   4. **Save.** When the clip end has passed and the footage is complete, the archiver joins the segments into one MP4 per camera (stream copy, `+faststart`) and deletes the temporary copies. It then adds "The clip is ready: …" to the Telegram message and sends a warning if the clip is partial or failed.
   5. **Next part.** If the clip reached 15 min while motion continues, and the camera allows next parts (NV13), a new event starts exactly where the clip ended. At most 3 parts.
5. **Viewer** (`surveillance-viewer`): a web page listing recent events, with playback, download and Meraki app links.

### Event folder on USB

```text
/mnt/camera-storage/events/YYYY/MM/DD/<YYYYMMDD-HHMMSS>/   (local time of the first alert)
    event.json      alerts, clip window, motion time, status, Telegram message IDs
    nv13.mp4        only for cameras that detected motion
    nm23.mp4
    .segments/      temporary copies while the event is open
```

Event status: `pending` (open), `extracting` (being saved), `done`, `partial` (gaps or missing start/end), `failed`.

---

## 4. Current configuration

### Hardware and network

| Item | Value |
|---|---|
| Computer | Raspberry Pi 5, 8 GB RAM, no RTC battery |
| OS | Debian 13 (Trixie), Python 3.13 |
| Network | Wi-Fi `wlan0`, PI_IP; name `raspberry.local` via Avahi (mDNS) |
| USB drive | SanDisk, ext4, 229 GB, mounted at `/mnt/camera-storage` (`nofail` in fstab) |
| Time zone | Europe/Prague (event IDs and messages in local time; segment names in UTC) |

### Cameras

| ID | Name | Address | Stream | Recording rate |
|---|---|---|---|---|
| `nv13` | NV13 | `rtsp://CAMERA_1_IP:9000/live` | H.264 3840×2160, about 8 fps | about 16 MB/min |
| `nm23` | NV-23 | `rtsp://CAMERA_2_IP:9000/live` | H.264 2688×1512, about 24 fps | about 2.7 MB/min |

MAC addresses (used to map Meraki alerts to cameras): NV13 `6c:7d:b7:64:1a:d5`, NV-23 `6c:ef:bd:d2:b2:4d`.

### Settings file — `~/surveillance/archive/settings.toml`

Changes take effect within a few seconds, with no restart. If the file has an error, the previous values stay in use and a Telegram warning is sent. Each change is logged in the archiver journal.

| Setting | Current value | Meaning |
|---|---|---|
| `[clip] pre_seconds` | **10** | Video kept before the first alert |
| `[clip] post_seconds` | **60** | Video kept after the motion has ended; any motion within this time extends the clip |
| `[clip] max_minutes` | **15** | Longest single clip |
| `[clip] max_parts` | **3** | Most parts one recording can have, including the first (at most 45 min) |
| `[motion] mode` | **`"on"`** | `off` = Meraki alerts only; `log` = measure and log only; `on` = extend clips |
| `[motion] ignore_above_percent` | **60** | A larger change is treated as a lighting change |
| `[motion.nv13] changed_percent` | **0.3** | NV13 motion threshold (clean picture) |
| `[motion.nv13] pixel_delta` | **25** | Brightness change (0–255) that counts as a changed pixel |
| `[motion.nv13] next_parts` | **true** | NV13 continues with a next part after 15 min |
| `[motion.nm23] changed_percent` | **4** | NV-23 motion threshold (busy picture: plants or shadows) |
| `[motion.nm23] pixel_delta` | **25** | |
| `[motion.nm23] next_parts` | **false** | NV-23 stops at 15 min |
| `[storage] retain_days` | **90** | Events older than this are deleted |
| `[storage] min_free_gb` | **20** | The oldest events are deleted while free space is below this |

`changed_percent = 100` turns the Pi's motion check off for a camera; its clips then follow Meraki alerts only.

How the thresholds were chosen (2026-11-15, from 42 h of data):
- **NV13:** almost all motion hits outside recordings come in clusters, meaning real movement. Random single hits happen less than once an hour.
- **NV-23:** at 4 % it gets about 1.1 hits per hour by day and 1.6 at night outside recordings. A person at night reached 2.9–4.6 %.

### All timers and limits

| Where | Timer or limit | Value |
|---|---|---|
| Recorder | RAM retention | 600 s (10 min) |
| | Segment length | keyframe-driven (FFmpeg `-segment_time 2`): about 2.93 s NV13, 4 s NV-23 |
| | Stalled camera restart | no new segment data for 35 s; restart after 5 s |
| | NTP wait at boot | up to 120 s (the Pi has no RTC battery), then records anyway |
| Events | Before / after motion | 10 s / 60 s (settings), plus 3 s padding on each side |
| | Duplicate alert | same alert ID, or same camera within 5 s |
| | Late-alert wait | saving waits at least 60 s after the last webhook |
| | Footage wait | up to 60 s after the clip end for the last segment and motion check |
| | Clip / parts limit | 15 min × 3 parts (settings); NV-23 has no next parts |
| | Shortest next part | a next part is made only if more than 10 s were cut off |
| Motion check | Sampling | first picture of each segment, 320×180 grayscale, FFmpeg run at low priority (`nice 10`) |
| | Start-up look-back | the last 300 s are analysed when the archiver starts |
| | Motion log | `/mnt/camera-storage/motion-log/YYYY-MM-DD.csv`, kept 14 days |
| Archiver | Main loop | every 5 s |
| | Health checks | every 30 s |
| | Camera warning | no new video for 60 s (60 s grace after start) |
| | Archive cleanup | every 10 min, and before each save when space is low |
| | Disk-full guard | below 3 GB free, the clip is not saved and a warning is sent |
| | Low-space warning | repeated at most every 6 h |
| | RAM buffer warning | above 80 % of `/run` |
| | FFmpeg join timeout | 600 s |
| Telegram | Archiver messages and edits | 3 attempts, 5 s then 10 s apart (timed-out sends are not repeated) |
| | Webhook alert | 2 attempts, 3 s apart (a timeout is not repeated) |
| | Meraki app link | opens at the alert time − 10 s |
| Viewer | Event list | last 14 days |
| | Login session | 30 days; failed login delayed 1 s; changing the password signs out all devices |
| | Open event page | refreshes every 15 s while the clip is being saved |
| System logs | journald | at most 200 MB, at least 2 GB kept free on the SD card |

### Telegram messages

- **Motion alert:**
  ```text
  Motion detected!
  Camera: <name>
  Time: <local time>
  Meraki app (camera) | Local video (home)
  ```
  Later edits add lines such as:
  - "The clip is ready: 4 min 20 s"
  - "(partial)", or "The clip was not saved"
  - ", motion continues", then "Clip 2 is ready: … | Local video"
  - ", stopped at the maximum length"
- **Warnings:**
  - A camera is not recording, and OK again.
  - The USB drive is not mounted, and OK again.
  - Low space, or disk full and the clip not saved.
  - RAM buffer over 80 %.
  - The settings file has an error.
  - A clip is partial or failed, with the reason.

---

## 5. Files and services

### On the Pi

```text
/home/alik/surveillance/
  recorder/recorder.py              RAM recorder
  webhook/app.py                    Meraki webhook + Telegram alert
  webhook/.venv/                    Python venv: Flask, Gunicorn (also used by the viewer)
  webhook/telegram_config.json      {"bot_token": ..., "chat_id": ...}   secret, mode 600, not in git
  webhook/.webhook_secret           Meraki shared secret                 secret, mode 600, not in git
  webhook/test_telegram.py          sends a test message
  archive/events.py                 shared event logic, settings loader, Telegram helpers
  archive/archiver.py               motion check, copy, join, health, cleanup
  archive/viewer.py                 web page on port 8080
  archive/settings.toml             timers and sensitivity
  archive/set_viewer_password.py    sets the viewer user/password
  archive/check_motion.py           tries the motion check on the newest segments
  archive/motion_report.py          Telegram summary of motion and recordings (last 24 h)
  archive/.viewer_auth.json         viewer user + scrypt password hash  mode 600, not in git
  archive/.viewer_session_key       random cookie signing key          mode 600, not in git
/run/surveillance-buffer/{nv13,nm23}/   RAM segments (tmpfs)
/mnt/camera-storage/events/             event archive
/mnt/camera-storage/motion-log/         motion log CSV files
/etc/systemd/journald.conf.d/50-surveillance.conf
```

### Services

| Service | Runs | Purpose |
|---|---|---|
| `surveillance-recorder` | `/usr/bin/python3 recorder.py` | RAM recorder; waits for NTP; keeps the buffer across restarts (`RuntimeDirectoryPreserve=yes`) |
| `surveillance-webhook` | Gunicorn, 1 worker, `127.0.0.1:5001` | Meraki webhook and Telegram alert |
| `ngrok` | ngrok agent, config `~/.config/ngrok/ngrok.yml` | Public HTTPS tunnel to port 5001 only |
| `surveillance-archiver` | `/usr/bin/python3 archiver.py` | Motion check, clip saving, health, cleanup |
| `surveillance-viewer` | Gunicorn, 1 worker × 8 threads, `0.0.0.0:8080` | Viewer web page (home network only) |
| `surveillance-report.timer` | runs `motion_report.py` | Tuning report; ran once on 2026-11-14 17:00, does not repeat |

The archiver and viewer require the USB mount (`RequiresMountsFor=/mnt/camera-storage`). All services restart automatically (`Restart=always`).

### In this repository

| Repo path | Purpose |
|---|---|
| `pi/surveillance/...` | Code and `settings.toml` (a template; the live file on the Pi is never overwritten by deploys) |
| `pi/systemd/*.service`, `*.timer`, `journald-50-surveillance.conf` | systemd units and the log cap |
| `pi/deploy.sh` | Deploy from the Mac. `--check` only tests; changes nothing |
| `pi/rollback.sh backup-<stamp>` | Restore a backup made by `deploy.sh` |

---

## 6. How to build it from scratch

Use this to rebuild the Pi, or to set up a replacement. Secrets (Telegram bot token, Meraki shared secret, ngrok auth token, viewer password) are never stored in this repo or in notes.

1. **Operating system.** Install Raspberry Pi OS / Debian 13 (Trixie). Then:
   - Set the hostname to `videorecorder`, create user `alik` and enable SSH.
   - Connect the Pi to the home Wi-Fi.
   - Set the time zone with `sudo timedatectl set-timezone Europe/Prague`.
   - Install packages with `sudo apt install ffmpeg python3-venv avahi-daemon`. Avahi provides the `raspberry.local` name.
2. **USB drive.**
   - Format the drive as ext4.
   - Add it to `/etc/fstab`: `UUID=<from blkid> /mnt/camera-storage ext4 defaults,nofail 0 2`.
   - Run `sudo mkdir -p /mnt/camera-storage && sudo mount -a`.
   - Create the folders: `sudo install -d -o alik -g alik /mnt/camera-storage/events /mnt/camera-storage/motion-log`.
3. **Code.** Copy `pi/surveillance/` to `/home/alik/surveillance/` (or use `pi/deploy.sh` once steps 4–5 exist). Create the Python environment:
   ```bash
   python3 -m venv ~/surveillance/webhook/.venv
   ~/surveillance/webhook/.venv/bin/pip install flask gunicorn
   ```
4. **Secrets** (mode 600, owner `alik`):
   - `~/surveillance/webhook/telegram_config.json` with `{"bot_token": "...", "chat_id": "..."}`.
   - `~/surveillance/webhook/.webhook_secret`: one line, the same shared secret as in Meraki.
   - Viewer login: `~/surveillance/webhook/.venv/bin/python ~/surveillance/archive/set_viewer_password.py` (asks for user and password, stores only a hash).
5. **ngrok.**
   - Install the ngrok agent and add the auth token.
   - In `~/.config/ngrok/ngrok.yml`, define a tunnel from the reserved domain (`https://example.ngrok-free.dev`) to `http://127.0.0.1:5001`.
   - Install it as a service with `ngrok service install --config ~/.config/ngrok/ngrok.yml`.
   - Only port 5001 is published; the viewer (8080) must never be tunnelled.
6. **systemd.**
   - Copy `pi/systemd/surveillance-*.service` to `/etc/systemd/system/`.
   - Copy `journald-50-surveillance.conf` to `/etc/systemd/journald.conf.d/50-surveillance.conf`.
   - Run:
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl restart systemd-journald
   sudo systemctl enable --now surveillance-recorder surveillance-webhook surveillance-archiver surveillance-viewer ngrok
   ```
7. **Meraki Dashboard.**
   - Add a webhook receiver with URL `https://example.ngrok-free.dev/meraki` and the shared secret from step 4.
   - Enable camera **motion alerts** for both cameras to that receiver, with snapshots.
8. **Check.**
   - `curl http://127.0.0.1:5001/health` returns `{"status":"ok"}`.
   - `python3 ~/surveillance/archive/check_motion.py` decodes all keyframes.
   - Walk in front of a camera: the Telegram alert arrives, and about 70 s after you leave the message gets "The clip is ready".
   - `http://raspberry.local:8080` shows the clip after login.
9. **Tune.** Run in `mode = "log"` for a day, then read the motion log, or run `python3 ~/surveillance/archive/motion_report.py --print`. Set `changed_percent` per camera, then switch to `mode = "on"`.

---

## 7. Daily operation and maintenance

Nothing needs regular attention. The Pi cleans up its own archive and reports problems on Telegram.

| Task | How |
|---|---|
| Watch clips at home | `http://raspberry.local:8080` |
| Change timers or sensitivity | `nano ~/surveillance/archive/settings.toml`; it takes effect in a few seconds, no restart. Check with `journalctl -u surveillance-archiver -n 3` |
| Try the motion check now | `python3 ~/surveillance/archive/check_motion.py` |
| Motion and recordings summary | `python3 ~/surveillance/archive/motion_report.py --print` (or without `--print` to send it to Telegram) |
| Change the viewer password | `~/surveillance/webhook/.venv/bin/python ~/surveillance/archive/set_viewer_password.py` |
| Service status | `systemctl status surveillance-recorder surveillance-webhook surveillance-archiver surveillance-viewer ngrok` |
| Logs | `journalctl -u surveillance-archiver -f` (or `-u surveillance-webhook`, `-u surveillance-recorder`) |
| Space | `df -h /mnt/camera-storage /run` |
| Deploy code changes (from the Mac) | `pi/deploy.sh --check`, then `pi/deploy.sh` (needs passwordless sudo on the Pi temporarily) |
| Undo a deploy | `pi/rollback.sh backup-<stamp>` |
| Make the report repeat weekly | edit `OnCalendar=Sat 17:00` in `/etc/systemd/system/surveillance-report.timer`, then `sudo systemctl daemon-reload` |

Temporary passwordless sudo for deploys:
- Enable: `echo 'alik ALL=(ALL) NOPASSWD: ALL' | sudo tee /etc/sudoers.d/90-alik-agent >/dev/null && sudo chmod 440 /etc/sudoers.d/90-alik-agent && sudo visudo -c`
- Remove: `sudo rm /etc/sudoers.d/90-alik-agent`.
- It is removed in the current state (verified 2026-11-15).

Reliability already in place:
- Automatic restart of everything after a power cut or crash; reboot and Wi-Fi recovery were tested.
- A stalled camera stream is restarted.
- An interrupted save is retried after restart.
- The USB mount is checked before every write.

---

## 8. Known limits and possible improvements

| Limit | Effect | Possible improvement |
|---|---|---|
| **Late Meraki alerts.** Usually 80 s late, but 5 % arrive more than 10 min late (up to 20 min on 14.11) | That footage has already left the 10-min RAM buffer, so the clip is partial or missing (a Telegram warning says so) | Move the buffer to `/dev/shm` (4 GB) and keep 25 min. Uses about 0.4–0.8 GB of the 6.9 GB free RAM. Deferred by the user |
| **NV-23 busy picture** | NV-23 clips often run longer, up to the 15-min cap | An exclusion mask for the moving area, or day/night thresholds |
| **Motion check samples one picture every 3–4 s** | Very short or very slow movement can be missed. Meraki alerts and the 60 s post time cover most of it | — |
| **Viewer uses plain HTTP** | Someone capturing traffic on the home Wi-Fi could read the login | HTTPS with a local certificate |
| **Telegram alert lost if Telegram is down for longer than the retries** | Meraki does not resend webhooks | — |
| **Camera unplugged and internet-down tests** not yet done | Expected behaviour: a camera warning, and alerts delivered late after the outage | Run these tests |

---

## 9. Security rules

- **Never** copy the Telegram bot token, Meraki shared secret, ngrok auth token or viewer password into this repo, notes, logs or chat. They live only in the mode-600 files listed in section 5, which are in `.gitignore`.
- The webhook only accepts requests with the correct shared secret (constant-time compare). It only downloads snapshots over HTTPS from `*.amazonaws.com`, up to 8 MB.
- The viewer:
  - It is reachable only on the home network; ngrok forwards port 5001 only.
  - Passwords are stored as salted scrypt hashes. The session cookie is signed with HMAC-SHA-256 and is HttpOnly with SameSite=Lax.
  - Redirects after login are restricted to local paths.
- All services run as `alik`, not root. The recorder, archiver and viewer also have `NoNewPrivileges`; the webhook and ngrok do not yet, which could be added.
- Remove temporary passwordless sudo after each deploy session.
