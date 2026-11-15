# Raspberry Pi Surveillance Recorder --- Project Progress

**Last updated:** 2026-11-09 (sections 19–28 are the current status and override older sections)\
**Host:** `videorecorder`\
**Linux user:** `alik`\
**Platform:** Raspberry Pi 5, 8 GB RAM, Debian GNU/Linux 13 (Trixie),
ARM64\
**Timezone:** `Europe/Prague` (UTC+01:00 at the time of the latest
tests)

This document consolidates the decisions, verified configuration, test
results, and outstanding work from the conversation. It is intended to
be the hand-off point for the next session.

------------------------------------------------------------------------

## 1. Project objective

Build a two-camera surveillance recorder using:

-   Two Meraki cameras, each providing one RTSP stream.
-   Frigate, already running separately.
-   Meraki motion-alert webhooks delivered to a local Flask receiver
    through ngrok.
-   Telegram notifications with the Meraki snapshot.
-   A **five-minute rolling video buffer in RAM**.
-   For each Meraki motion event, save footage from **both cameras**,
    covering:
    -   60 seconds before the motion event, and
    -   60 seconds after the motion event.
-   Store permanent event clips on the USB drive, without continuously
    recording to USB.

The event time must be based on Meraki's `occurredAt` field, not webhook
arrival time.

### Important timing fact

Meraki webhooks were observed arriving approximately **75--108 seconds
after** `occurredAt`. Since the requested clip ends at event time +60
seconds, the video is expected to have already been captured when the
webhook arrives. The buffer must retain enough history to cover the 60
seconds before the event plus this delivery delay. A five-minute rolling
buffer was selected.

------------------------------------------------------------------------

## 2. Hardware, operating system, and clock

  Item       Verified information
  ---------- -------------------------------------
  Device     Raspberry Pi 5
  RAM        8 GB
  CPU        4 cores
  Hostname   `videorecorder`
  User       `alik`
  OS         Debian GNU/Linux 13 (Trixie), ARM64
  FFmpeg     `7.1.5-0+deb13u1+rpt2`
  Timezone   `Europe/Prague`
  NTP        Active; system clock synchronized

Latest clock sample supplied:

``` text
2026-11-07T23:47:45,750269811+01:00
```

Unix timestamp from an earlier sample:

``` text
1794091568
```

The clock is synchronized. The recorder should nevertheless use UTC
timestamps internally to avoid timezone ambiguity.

------------------------------------------------------------------------

## 3. USB storage

A SanDisk USB drive is mounted and was verified as follows:

  Item                       Value
  -------------------------- -----------------------
  Device                     `/dev/sda1`
  Filesystem                 ext4
  Mount point                `/mnt/camera-storage`
  Approximate usable size    229 GiB
  Free space at last check   217 GiB

Existing intended paths:

-   Frigate media: `/mnt/camera-storage/frigate`
-   Backups: `/mnt/camera-storage/backups`
-   Planned event archive: `/mnt/camera-storage/events`

The event archive directory was included in the latest proposed
directory-creation command, but **the user has not yet confirmed that
command was executed**. Verify it before assuming it exists.

------------------------------------------------------------------------

## 4. Cameras and RTSP streams

  --------------------------------------------------------------------------------------------
  Camera            Address             RTSP URL                             Video
  ----------------- ------------------- ------------------------------------ -----------------
  NV13              `CAMERA_1_IP`   `rtsp://CAMERA_1_IP:9000/live`   H.264, 3840×2160,
                                                                             observed 8 fps in
                                                                             a decode test

  NM23              `CAMERA_2_IP`   `rtsp://CAMERA_2_IP:9000/live`   H.264, 2688×1512,
                                                                             approximately
                                                                             23.98 fps
  --------------------------------------------------------------------------------------------

Both cameras use RTSP TCP port 9000, which was reachable from the Pi.
Each camera has one stream and its own motion detection.

### H.264 startup warnings

Both cameras repeatedly produced startup warnings such as:

``` text
non-existing PPS 0 referenced
decode_slice_header error
no frame!
```

These warnings did not prevent successful decoding in the 30-second
tests:

-   NV13 decoded 241 frames over approximately 29.25 seconds.
-   NM23 decoded 718 frames over approximately 29.69 seconds.

They also did not prevent the segment-writing tests from creating
readable MPEG-TS segments. Continue monitoring this behavior; do not
assume the warnings are harmless under every reconnect or recording
condition.

------------------------------------------------------------------------

## 5. Measured stream data and RAM sizing

A 60-second stream-copy measurement was performed using FFmpeg:

``` bash
ffmpeg -hide_banner -loglevel error \
  -rtsp_transport tcp \
  -i rtsp://CAMERA_1_IP:9000/live \
  -t 60 -map 0:v:0 -c copy -f mpegts pipe:1 2>/dev/null | wc -c
```

The same test was run for the NM23 URL.

Measured sizes:

  Camera       Bytes per 60 seconds   Approx. MB/min
  ---------- ---------------------- ----------------
  NV13                   15,854,792            15.85
  NM23                    2,703,440             2.70
  Combined               18,558,232            18.56

Approximate combined storage rates if continuously written:

-   1.11 GB/hour
-   26.72 GB/day

A 120-second clip from both cameras is approximately 37.1 MB, before
container overhead and GOP-boundary padding.

A five-minute combined RAM buffer was estimated at approximately **93
MB** based on these measurements.

### Latest memory check

User supplied:

``` text
Filesystem      Size  Used Avail Use% Mounted on
tmpfs           1.6G   22M  1.6G   2% /run
```

``` text
Mem: 7.9Gi total, 1.4Gi used, 413Mi free,
     6.2Gi buff/cache, 6.5Gi available
Swap: 2.0Gi total, 0B used
```

This indicates ample headroom for the proposed RAM buffer.

------------------------------------------------------------------------

## 6. Docker, MQTT, and Frigate

Project directory:

``` text
/home/alik/surveillance
```

Docker network:

``` text
surveillance-net
```

Containers:

-   `mosquitto` --- `eclipse-mosquitto:2`
-   `frigate` --- `ghcr.io/blakeblackshear/frigate:stable`

Both containers were running; Frigate was reported healthy.

Frigate UI:

``` text
https://PI_IP:8971
```

Compose configuration included:

-   Mosquitto config/data/log volumes.
-   Frigate config at `./frigate/config`.
-   Frigate media at `/mnt/camera-storage/frigate:/media/frigate`.
-   `/tmp/cache` tmpfs, sized at 1,000,000,000 bytes.
-   Frigate shared memory size 512 MB.
-   Published Frigate port 8971.
-   External Docker network `surveillance-net`.

Mosquitto is configured with authentication and persistence. MQTT users
`frigate` and `notifier` exist. Passwords are intentionally not recorded
here.

The Frigate configuration shown during the conversation had MQTT
enabled, record enabled, snapshots enabled, and `version: 0.18-0`, but
**no camera definitions**. The existing `record.motion.days` setting was
identified as not being the correct Frigate retention setting.

**Do not alter Frigate as part of the next step.** The planned
RAM-buffer/event-recorder service is separate and should be validated
independently first. Do not assume Frigate is currently recording either
camera.

------------------------------------------------------------------------

## 7. Meraki webhook, ngrok, and Telegram

### ngrok

-   Installed version: `3.39.13`
-   Executable: `/usr/local/bin/ngrok`
-   Config: `/home/alik/.config/ngrok/ngrok.yml`
-   Public domain:

``` text
https://example.ngrok-free.dev
```

-   Meraki webhook endpoint:

``` text
https://example.ngrok-free.dev/meraki
```

-   Local webhook listener port: `5001`
-   ngrok service forwards the public domain to port 5001.

The ngrok systemd service is enabled and was reported active. It
requires `surveillance-webhook.service`.

Do not change the public URL or expose the ngrok auth token.

### Flask webhook receiver

Directory:

``` text
/home/alik/surveillance/webhook
```

Python virtual environment:

``` text
/home/alik/surveillance/webhook/.venv
```

Files include:

-   `app.py`
-   `.webhook_secret`
-   `telegram_config.json`
-   `get_chat_id.py`
-   `setup_telegram.py`
-   `test_telegram.py`

Flask and Gunicorn are installed.

Systemd service:

``` text
/etc/systemd/system/surveillance-webhook.service
```

The service runs Gunicorn with one worker, bound to `127.0.0.1:5001`,
from the webhook directory.

Health endpoint:

``` bash
curl http://127.0.0.1:5001/health
```

Expected result:

``` json
{"status":"ok"}
```

The webhook service was reported enabled and active. Avoid starting a
second manual Gunicorn process, because an earlier manual process caused
an address-in-use conflict.

### Telegram

Telegram bot notification is working. A motion notification with the
Meraki snapshot was confirmed for both cameras.

Telegram chat ID:

``` text
68232981
```

Telegram bot token is stored locally in `telegram_config.json`; do not
copy it into notes, logs, or chat.

### Existing webhook behavior

The receiver:

1.  Accepts `POST /meraki`.
2.  Requires a valid `sharedSecret`, compared with the local
    `.webhook_secret`.
3.  Ignores non-motion alerts (`alertTypeId` other than `motion_alert`).
4.  For motion alerts, sends a Telegram photo using `alertData.imageUrl`
    when available; otherwise sends a text message.
5.  Restricts the snapshot URL to HTTPS Amazon AWS hostnames and limits
    the download size.
6.  Returns a successful response after notification delivery.

The existing `app.py` has **not yet been modified to save video clips**.
Keep the existing Telegram behavior intact when adding recorder
integration.

Secrets are intentionally excluded from this progress file.

### Meraki event fields

Example event data included:

-   `alertType`: `"Motion detected"`
-   `alertTypeId`: `"motion_alert"`
-   `deviceName`: e.g. `"NV13 - 6c:7d:b7:64:1a:d5"`
-   `alertData.motionDetectorAllowsRecap`: `true`
-   `imageUrl`: signed Amazon S3 URL
-   `motionRecapEnabled`: `true`
-   `imageEnabled`: `true`
-   `occurredAt`: UTC timestamp, e.g. `2026-11-07T21:45:07.987000Z`

A non-motion `power_supply_down` alert was also received and correctly
ignored.

------------------------------------------------------------------------

## 8. FFmpeg segment tests completed

### NV13 timestamped filename segment test

A test directory was created under `/run` after correcting permissions:

``` bash
sudo mkdir -p /run/surveillance-test
sudo chown alik:alik /run/surveillance-test
```

Command tested:

``` bash
ffmpeg -hide_banner -loglevel warning \
  -rtsp_transport tcp \
  -i rtsp://CAMERA_1_IP:9000/live \
  -t 20 -an -map 0:v:0 -c copy \
  -f segment -segment_time 2 -strftime 1 \
  -reset_timestamps 1 \
  /run/surveillance-test/nv13-%Y%m%d-%H%M%S.ts
```

It created six timestamped files, approximately 3.3 MB total:

``` text
nv13-20261107-234004.ts
nv13-20261107-234007.ts
nv13-20261107-234010.ts
nv13-20261107-234013.ts
nv13-20261107-234016.ts
nv13-20261107-234019.ts
```

The segment durations were all approximately 2.9328 seconds.

This confirms the NV13 stream can be copied into independently readable
MPEG-TS segments. The actual segment duration is longer than the
requested 2 seconds because the segmenter waits for keyframes.

### NM23 segment test

A directory was created:

``` text
/run/surveillance-test/nm23
```

Command tested:

``` bash
ffmpeg -hide_banner -loglevel error \
  -rtsp_transport tcp \
  -i rtsp://CAMERA_2_IP:9000/live \
  -t 20 -an -map 0:v:0 -c copy \
  -f segment -segment_time 2 -strftime 1 \
  -reset_timestamps 1 \
  /run/surveillance-test/nm23/nm23-%Y%m%d-%H%M%S.ts
```

It created six files. Their durations:

``` text
4.003889
4.003889
4.003889
4.003889
4.045589
0.250233
```

The final 0.25-second file is a short final segment caused by stopping
the 20-second test. It must not be treated as a complete segment in the
permanent archive.

This confirms NM23 also supports MPEG-TS segment output. Its keyframe
interval is approximately 4 seconds.

### Keyframe / segment boundary implications

Observed approximate keyframe intervals:

-   NV13: 3 seconds.
-   NM23: 4 seconds.

With stream copy, segment boundaries align to keyframes. As a result,
actual segments are longer than `segment_time=2`. Archived clips will
need to include complete boundary segments, so their total duration may
extend a few seconds beyond the requested 60-second boundaries. Exact
frame-accurate 60-second cuts would require re-encoding or more complex
processing.

------------------------------------------------------------------------

## 9. Timestamp investigation --- unresolved and important

This is the most important technical item still to resolve.

The camera packet timestamps in an NV13 segment were inspected:

``` bash
ffprobe -v error \
  -show_entries packet=pts_time,dts_time \
  -select_streams v:0 \
  -of csv=p=0 \
  /run/surveillance-test/nv13-20261107-234004.ts | head -5
```

Output:

``` text
1.400000,1.400000,
1.533311,1.533311,
1.666611,1.666611,
1.733267,1.733267,
1.866578,1.866578,
```

These are segment-relative timestamps, not UTC wall-clock time.

FFmpeg supports this input option:

``` text
-use_wallclock_as_timestamps <boolean>
```

Two tests were performed:

**Test A --- use wallclock option without `-copyts`:**

``` bash
ffmpeg -hide_banner -loglevel error \
  -rtsp_transport tcp \
  -use_wallclock_as_timestamps 1 \
  -i rtsp://CAMERA_1_IP:9000/live \
  -t 15 -an -map 0:v:0 -c copy \
  -f segment -segment_time 2 \
  -reset_timestamps 0 \
  -segment_list /run/surveillance-test/wallclock/index.csv \
  -segment_list_type csv \
  /run/surveillance-test/wallclock/nv13-%03d.ts
```

Index output started at zero and ended at approximately 15 seconds:

``` text
nv13-000.ts,0.000000,4.644478
nv13-001.ts,4.714200,7.643922
nv13-002.ts,7.713356,10.651211
nv13-003.ts,10.711989,13.655100
nv13-004.ts,13.716722,15.053867
```

**Test B --- add `-copyts`:**

``` bash
ffmpeg -hide_banner -loglevel error \
  -rtsp_transport tcp \
  -use_wallclock_as_timestamps 1 \
  -i rtsp://CAMERA_1_IP:9000/live \
  -copyts \
  -t 15 -an -map 0:v:0 -c copy \
  -f segment -segment_time 2 \
  -reset_timestamps 0 \
  -segment_list /run/surveillance-test/wallclock2/index.csv \
  -segment_list_type csv \
  /run/surveillance-test/wallclock2/nv13-%03d.ts
```

Index output:

``` text
nv13-000.ts,0.000000,0.000000
```

Pi Unix time at that point was:

``` text
1794091568
```

Neither test provided usable Unix-time segment timestamps. Do not assume
`-use_wallclock_as_timestamps 1` or `-copyts` solves event-time mapping.

### Recommended next design investigation

A Python segment index using the Pi's UTC system clock was proposed, but
**has not been implemented or proven**.

Potential approach:

-   Start FFmpeg with timestamped segment filenames.
-   Have a manager process record the time each segment starts and
    finishes, using UTC wall-clock time.
-   Keep the active/incomplete segment distinguishable from completed
    segments.
-   Only select completed segments for archival.
-   Map Meraki's UTC `occurredAt` against the recorded segment time
    intervals.

However, be careful: a filename timestamp generated by FFmpeg `strftime`
is the local wall-clock time when the segment is opened, not a guarantee
of the exact first video frame's capture time. Segment start time must
be measured/validated, and RTSP buffering/reconnects may introduce
offset. Do not claim accurate event alignment until tested.

Other approaches may be preferable, such as a recorder supervisor that
observes segment creation and records open/close times, or assigning
wall-clock timestamps through a tested FFmpeg filter/input strategy. Any
implementation must account for RTSP buffering, GOP alignment,
reconnects, and clock synchronization.

------------------------------------------------------------------------

## 10. Directory creation --- status is not yet confirmed

The latest proposed command was:

``` bash
sudo install -d -o alik -g alik -m 750 \
  /run/surveillance-buffer \
  /run/surveillance-buffer/nv13 \
  /run/surveillance-buffer/nm23

sudo install -d -o alik -g alik -m 750 \
  /mnt/camera-storage/events

mkdir -p ~/surveillance/recorder
```

The user said they think the directories may already have been created
and asked to check. **No output confirming execution or existence was
provided yet.**

Run this verification command next:

``` bash
ls -ld \
  /run/surveillance-buffer \
  /run/surveillance-buffer/nv13 \
  /run/surveillance-buffer/nm23 \
  /mnt/camera-storage/events \
  ~/surveillance/recorder
```

Expected owner/group for the `/run` and USB event directories: `alik`
(group `alik`), with permissions similar to `drwxr-x---`.

If a path is missing, create only the missing directories with the
`sudo install -d` command above.

Remember: `/run` is tmpfs and is cleared at reboot. A future systemd
service or tmpfiles configuration must recreate the buffer directories
at startup.

Test directories currently known to have been created:

-   `/run/surveillance-test`
-   `/run/surveillance-test/nm23`
-   `/run/surveillance-test/wallclock`
-   `/run/surveillance-test/wallclock2`

The last two were created by commands that included `mkdir -p`; their
existence is likely, but has not been separately listed.

------------------------------------------------------------------------

## 11. Agreed implementation plan

Proceed in small, verifiable steps:

1.  Verify the five permanent working directories listed in Section 10.
2.  Resolve and test accurate segment-to-wall-clock mapping. This must
    happen before implementing event extraction.
3.  Build a standalone recorder service for both RTSP streams, writing
    short MPEG-TS segments to RAM.
4.  Implement a five-minute retention policy that deletes only old,
    completed segments.
5.  Add reconnect handling and health/status reporting for both camera
    streams.
6.  Validate memory use and confirm both streams remain near real time.
7.  Implement event extraction using Meraki `occurredAt`:
    -   interval start = event time −60 seconds;
    -   interval end = event time +60 seconds;
    -   save both cameras;
    -   include complete keyframe-aligned segments covering the
        interval;
    -   avoid copying incomplete segments;
    -   account for overlapping events and duplicate webhook deliveries.
8.  Save event folders/clips under `/mnt/camera-storage/events`.
9.  Integrate with the existing Flask webhook while preserving Telegram
    photo notifications.
10. Test with a real motion event and verify the archived clips' actual
    start/end times and playback.
11. Add systemd service dependencies/startup ordering and reboot tests.
12. Add disk-space monitoring/retention for the permanent USB archive.

### Event handling requirements

-   Parse `occurredAt` as a UTC timestamp (example ends with `Z`).
-   Do not use webhook receipt time as the event time.
-   Save both camera views for each motion event, as previously agreed.
-   Handle overlapping event intervals safely.
-   Deduplicate repeated webhook deliveries.
-   Ensure an event is not reported as successfully archived if required
    footage is missing.
-   Keep event archive writes off the RAM buffer's active segment files
    until they are complete.
-   Preserve existing Telegram behavior and secrets.

------------------------------------------------------------------------

## 12. Current status summary

  -----------------------------------------------------------------------
  Component                           Status
  ----------------------------------- -----------------------------------
  Raspberry Pi / Debian / FFmpeg      Verified

  USB ext4 storage mounted            Verified

  Docker / Mosquitto                  Running previously

  Frigate container                   Healthy previously; camera config
                                      not yet completed

  NV13 RTSP decode                    Tested successfully

  NM23 RTSP decode                    Tested successfully

  NV13 MPEG-TS segmentation           Tested; segments independently
                                      readable

  NM23 MPEG-TS segmentation           Tested; segments created

  Keyframe intervals                  Approx. 3 sec NV13 / 4 sec NM23

  Five-minute RAM buffer              Not implemented yet

  Accurate UTC-to-segment mapping     Not solved yet

  Meraki webhook                      Working

  ngrok tunnel                        Working and systemd-managed

  Telegram notifications              Working for both cameras

  Video event extraction              Not implemented

  Event archive integration           Not implemented

  Permanent buffer/event directories  Proposed, but existence not yet
                                      confirmed
  -----------------------------------------------------------------------

------------------------------------------------------------------------

## 13. Safety and operational notes

-   Never paste or store the Telegram bot token, ngrok auth token, MQTT
    passwords, or webhook shared secret in progress notes.
-   Do not replace `app.py` without first backing it up.
-   Do not start a second manual Gunicorn process while the systemd
    webhook service is active.
-   Do not modify Frigate or the working webhook until the standalone
    recorder has been tested.
-   `/run` contents disappear on reboot; permanent event clips belong on
    `/mnt/camera-storage`.
-   Monitor the USB archive capacity. The measured continuous stream
    rate would consume roughly 26.7 GB/day, which is why the chosen
    design saves only motion-event clips.
-   The test directories contain temporary test data and can be removed
    after the permanent recorder is working and the tests are no longer
    needed.

------------------------------------------------------------------------

## 14. Immediate next action

Run the directory verification command from Section 10 and share its
output. Then continue with the unresolved UTC segment-time mapping
investigation before installing the permanent two-camera recorder.


---

# Session update — 2026-11-08 (authoritative current status)

This update records the work completed after the original progress document was created. **Where this section conflicts with older sections above, this newer section is authoritative.** In particular, the original directory status, implementation plan, current status table, and immediate next action are now superseded.

## 15. Standalone two-camera RAM recorder — implemented and tested

A standalone Python recorder now exists at:

```text
/home/alik/surveillance/recorder/recorder.py
```

It runs one FFmpeg process per camera and writes MPEG-TS segments into:

```text
/run/surveillance-buffer/nv13
/run/surveillance-buffer/nm23
```

The recorder's current settings (as implemented in the script) are:

| Setting | Value |
|---|---:|
| RAM segment retention | `330` seconds |
| Cleanup check interval | `5` seconds |
| Stream stall timeout | `35` seconds |
| FFmpeg restart delay | `5` seconds |
| FFmpeg segment target | `2` seconds |
| Video handling | H.264 stream copy; no re-encoding |
| Segment filename clock | UTC (`TZ=UTC`) |

Camera URLs configured in the script:

```text
nv13: rtsp://CAMERA_1_IP:9000/live
nm23: rtsp://CAMERA_2_IP:9000/live
```

The segment target is 2 seconds, but actual durations follow each camera's keyframes:

- NV13 segments measured at approximately `2.9328` seconds.
- NM23 segments measured at approximately `4.0039` seconds, with one observed segment at `4.0873` seconds.

The script sorts segments by their UTC timestamped filenames, checks activity by observing the newest segment file's name/size/mtime, restarts a camera's FFmpeg process if the stream stalls, and removes expired completed segments while protecting the newest potentially active segment.

The script was syntax-checked successfully with:

```bash
python3 -m py_compile ~/surveillance/recorder/recorder.py
```

### Segment and playback validation

The manual recorder test ran for more than seven minutes. During that test:

- NV13 and NM23 both continued producing segments.
- Four recent segments (two per camera) were checked with `ffprobe`.
- Observed durations matched the expected keyframe-aligned intervals.
- Four recent segments (two per camera) were decoded with FFmpeg.
- All four returned `DECODE OK`.
- The RAM buffer reached `82M` during the longer manual test.
- Automatic cleanup messages were observed for both cameras.
- No FFmpeg exit, restart, stopping, stall, or error messages were found in the inspected test log.

Example cleanup messages included entries such as:

```text
2026-11-07T23:13:54+00:00 nv13: expired nv13-20261107T230820Z.ts
2026-11-07T23:13:54+00:00 nm23: expired nm23-20261107T230820Z.ts
```

The number of files stabilized rather than increasing without bound, consistent with the 330-second retention policy.

### Important nuance about segment files

A newest segment with size `0` was observed for NM23 while FFmpeg was running. This is consistent with a newly opened segment waiting for its next keyframe. It is not, by itself, proof of a fault. Event extraction must never copy a segment merely because its filename exists; it must use only completed/stable segments.

## 16. systemd service — installed, enabled, and reboot-tested

A systemd unit was created at:

```text
/etc/systemd/system/surveillance-recorder.service
```

Its verified contents are:

```ini
[Unit]
Description=Two-Camera RAM Rolling Recorder
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=alik
Group=alik
WorkingDirectory=/home/alik/surveillance/recorder

RuntimeDirectory=surveillance-buffer
RuntimeDirectoryMode=0750

ExecStart=/usr/bin/python3 -u /home/alik/surveillance/recorder/recorder.py

Restart=always
RestartSec=5

KillSignal=SIGTERM
TimeoutStopSec=15

NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

The unit passed:

```bash
sudo systemd-analyze verify /etc/systemd/system/surveillance-recorder.service
```

It was enabled and started with:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now surveillance-recorder.service
```

At the time of the status check, systemd reported:

```text
Loaded: loaded (...; enabled; preset: enabled)
Active: active (running)
```

The service ran the Python manager and two FFmpeg child processes, one for each RTSP stream.

### Ownership and permissions

The user's identity was confirmed:

```text
uid=1000(alik) gid=984(docker)
groups=... 1000(alik)
```

The service deliberately uses `User=alik` and `Group=alik`. This is valid because `alik` is a supplementary group for the account, and the service's runtime directory is owned by `alik:alik`.

The recorder directory and event directory were observed as:

```text
/home/alik/surveillance/recorder   alik:docker
/mnt/camera-storage/events         alik:alik
```

Before the systemd service was introduced, `/run/surveillance-buffer` had been manually created as `root:root`. The service's `RuntimeDirectory` setting now creates the top-level directory with owner/group `alik:alik` and mode `0750` on service startup. The Python script creates the `nv13` and `nm23` subdirectories.

After systemd startup, the user verified:

```text
/run/surveillance-buffer       alik:alik  drwxr-x---
/run/surveillance-buffer/nv13  alik:alik  drwxr-x---
/run/surveillance-buffer/nm23  alik:alik  drwxr-x---
```

The segment files created under systemd were owned by `alik:alik`.

### Manual test process stopped

The earlier manual recorder process (PID `56420`) was stopped cleanly before the systemd service was started. The shell reported the background job as `Done`, and `ps` showed no process with PID `56420`. This avoided running duplicate recorder instances.

### Reboot test — passed

The Raspberry Pi was rebooted with:

```bash
sudo reboot
```

The SSH connection reset during reboot, which was expected. The user reconnected successfully to `username@PI_IP`.

After reboot, the user verified:

- `surveillance-recorder.service` was `enabled`.
- The service was `active (running)`.
- The service started at `2026-11-08 00:21:23 CET`.
- Python manager PID was `1620`.
- NV13 FFmpeg PID was `1631`.
- NM23 FFmpeg PID was `1632`.
- `/run/surveillance-buffer` was recreated automatically.
- Both camera subdirectories were recreated.
- New timestamped segments appeared for both cameras.

The post-reboot buffer listing included:

```text
nv13-20261107T232158Z.ts
nv13-20261107T232155Z.ts
nv13-20261107T232152Z.ts

nm23-20261107T232154Z.ts
nm23-20261107T232158Z.ts
nm23-20261107T232150Z.ts
```

The newest NM23 segment was `0` bytes at the instant of inspection, consistent with an active segment awaiting a keyframe as noted above.

**Conclusion:** automatic service startup, RAM directory recreation, and reconnection to both camera streams have all been demonstrated after a real reboot.

## 17. Current authoritative paths and service commands

### Paths

| Purpose | Path |
|---|---|
| Recorder Python script | `/home/alik/surveillance/recorder/recorder.py` |
| Recorder working directory | `/home/alik/surveillance/recorder` |
| systemd unit | `/etc/systemd/system/surveillance-recorder.service` |
| RAM buffer root | `/run/surveillance-buffer` |
| NV13 RAM segments | `/run/surveillance-buffer/nv13` |
| NM23 RAM segments | `/run/surveillance-buffer/nm23` |
| Permanent event archive | `/mnt/camera-storage/events` |

`/run` is tmpfs. Its contents are expected to disappear on reboot; systemd recreates the buffer root and the Python script recreates the camera subdirectories.

### Useful commands

Check service:

```bash
sudo systemctl status surveillance-recorder.service --no-pager
```

Check whether it is running:

```bash
systemctl is-active surveillance-recorder.service
```

Follow live service logs:

```bash
sudo journalctl -u surveillance-recorder.service -f
```

Show recent service logs:

```bash
sudo journalctl -u surveillance-recorder.service -n 100 --no-pager
```

Restart service (only when needed):

```bash
sudo systemctl restart surveillance-recorder.service
```

Stop service:

```bash
sudo systemctl stop surveillance-recorder.service
```

Do not start another manual `python3 recorder.py` process while the systemd service is active.

## 18. Current status and next work

| Component | Current status |
|---|---|
| Raspberry Pi / Debian / FFmpeg | Verified |
| USB ext4 storage mounted | Verified previously |
| USB event directory | Confirmed present and owned by `alik:alik` |
| NV13 RTSP stream | Recording through systemd |
| NM23 RTSP stream | Recording through systemd |
| MPEG-TS segment creation | Verified |
| Segment playback/decode | Verified for recent segments from both cameras |
| 330-second RAM cleanup | Observed working in manual test |
| Camera stall/restart logic | Implemented; no restart observed in the test period |
| systemd service | Enabled and active |
| Service startup after reboot | Verified |
| RAM directory recreation after reboot | Verified |
| Both cameras reconnect after reboot | Verified |
| Accurate UTC-to-video-frame alignment | **Not yet solved or validated** |
| Meraki webhook | Working previously; not modified in this phase |
| Telegram motion notifications | Working previously; not modified in this phase |
| Video event extraction | Not implemented |
| Saving both camera clips per event | Not implemented |
| Duplicate/overlapping event handling | Not implemented |
| Permanent archive retention / disk monitoring | Not implemented |

### Next session — recommended first task

Do not modify the running recorder service yet. The next engineering task is to validate the relationship between:

1. Meraki's UTC `occurredAt` timestamp,
2. the UTC timestamp in each FFmpeg segment filename, and
3. the actual capture time of frames inside each segment.

The earlier `-use_wallclock_as_timestamps` and `-copyts` experiments did not produce usable Unix timestamps. Filename time is the time FFmpeg opens a segment; it is **not yet proven to be the exact capture time of the first frame**.

Recommended next test:

1. Trigger one real Meraki motion event.
2. Record its exact `occurredAt` value from the webhook log/payload (do not share secrets or signed image URLs).
3. Note the matching segment filenames produced by both cameras around that event.
4. Compare the timing and assess RTSP buffering and keyframe alignment.
5. Establish a safe segment-selection margin before implementing the archiver.

Once timing is validated, implement a separate event-extraction component that:

- uses `occurredAt`, never webhook receipt time;
- selects footage covering event time −60 seconds through event time +60 seconds;
- saves footage from **both** cameras;
- copies only completed segments;
- handles keyframe-aligned boundary padding;
- handles duplicate webhook deliveries and overlapping event windows;
- reports missing footage rather than silently creating incomplete clips;
- writes permanent clips to `/mnt/camera-storage/events`;
- preserves the existing Telegram snapshot notification behavior.

The observed Meraki webhook delivery delay (approximately 75–108 seconds) and the 330-second RAM retention provide useful margin, but the actual event-time mapping still needs validation.

### Scope protection

The following components were not changed during this recorder work:

- Frigate configuration or container.
- Existing Flask webhook application.
- Telegram notification implementation or credentials.
- ngrok configuration or public URL.

Keep the recorder separate until event extraction is independently tested. Never paste the Telegram bot token, ngrok auth token, MQTT passwords, or webhook shared secret into chat or progress notes.

---

**End of 2026-11-08 hand-off update.**

---

# Session update — 2026-11-09 (authoritative current status)

**Where this section conflicts with older sections, this section is authoritative.**

## 19. Decisions

- Meraki camera motion detection stays the only event trigger. Frigate is not used for detection or recording.
- The custom RAM recorder stays. Only event clips are written to USB.
- The local link opens a small LAN-only viewer on the Pi, not Frigate.
- Precise timestamp calibration was dropped as a separate phase. Segments are selected by their UTC filename time with 3 s padding on each side; ±a few seconds is acceptable.

## 20. Source code in this repository

All Pi code is now versioned in this repo under `pi/` and deployed with `scp`:

| Repo path | Pi path |
|---|---|
| `pi/surveillance/archive/events.py` | `~/surveillance/archive/events.py` (shared event logic) |
| `pi/surveillance/archive/archiver.py` | `~/surveillance/archive/archiver.py` |
| `pi/surveillance/archive/viewer.py` | `~/surveillance/archive/viewer.py` |
| `pi/surveillance/archive/set_viewer_password.py` | `~/surveillance/archive/set_viewer_password.py` |
| `pi/surveillance/webhook/app.py` | `~/surveillance/webhook/app.py` |
| `pi/surveillance/recorder/recorder.py` | `~/surveillance/recorder/recorder.py` |
| `pi/systemd/*.service` | `/etc/systemd/system/` |
| `pi/systemd/journald-50-surveillance.conf` | `/etc/systemd/journald.conf.d/50-surveillance.conf` |

The earlier `*.bak-20261109` backups on the Pi were deleted (section 27); the previous versions are in git history.

Deploy pattern: `scp` the file to `/tmp` on the Pi, check it with `~/surveillance/webhook/.venv/bin/python -m py_compile`, copy it into place, then `sudo systemctl restart <service>` and check the journal.

Agent SSH access: key `~/.ssh/example_ssh_key` on the Mac (no passphrase, dedicated to this Pi). Passwordless sudo (`/etc/sudoers.d/90-alik-agent`) was removed on 2026-11-09, so `sudo` on the Pi now asks for `alik`'s password.

## 21. How an event is processed

1. Meraki webhook → `app.py` validates the secret and ignores non-motion alerts (unchanged).
2. `events.register_alert()` attaches the alert to an event on USB:
   - **Duplicate** (same `alertId`, or same camera within 5 s) → counted, no second Telegram message.
   - **Grouping / extension** (since 2026-11-09 14:50): an alert from either camera joins a still-pending event if it occurs no later than 60 s after the event's last alert (continuing motion extends the clip), or up to 70 s before its first alert (out-of-order delivery). An event's alerts may span at most 300 s, to stay inside the 600 s RAM buffer. Otherwise a new event is created.
   - Meraki sends no "motion ended" webhook, so "motion finished" means the last motion alert in the event. Each alert stores `alert_data_keys` (field names only) to check whether Meraki ever includes a duration or end time.
   - Otherwise a new event is created.
3. Telegram photo is sent as before, with the time in local time and two links:
   - **Meraki app (camera)**: `https://dashboard.meraki.com<path from deviceUrl>?timestamp=<occurredAt − 10 s, ms>`. Verified on iOS 2026-11-09: opens the Meraki app on the triggering camera at the event time. The shard host from `deviceUrl` (`n311.dashboard.meraki.com`) and `account.meraki.com` only open the website. Fallback when `deviceUrl` is missing: the Vision video wall link (`MERAKI_VISION_URL`), which does not show video on the phone.
   - **Local video (home)**: `http://raspberry.local:8080/e/<event id>` (mDNS name via Avahi; currently Wi-Fi IP PI_IP, earlier Ethernet PI_IP).
   - If the snapshot download fails, the text message with links is still sent.
   - If Telegram fails, HTTP 500 is returned. Meraki was observed **not** to retry on 2026-11-09, so that notification is lost.
4. `surveillance-archiver.service` extracts the clips once the window `[first alert −13 s, last alert +63 s]` (10 s before / 60 s after, plus 3 s padding each side) has completed segments in RAM, and at least 60 s after the last webhook so late alerts can still extend the event. **Only cameras whose own alert is part of the event are saved**: one clip if only one camera detected motion, both if both did within the same event. If no alert maps to a known camera, all cameras are saved. Segments are joined with the FFmpeg concat demuxer, stream copy, `+faststart` MP4. About 2.5 s of CPU time per event.
5. The status is `done`, `partial` (late start, early end, or gap > 10 s), or `failed`. Anything other than `done` sends a Telegram warning listing the problems.

Archive layout:

```text
/mnt/camera-storage/events/YYYY/MM/DD/<YYYYMMDD-HHMMSS local>/
    event.json   nv13.mp4   nm23.mp4
```

Measured size: a 2-camera event of about 140 s is about 59 MB (NV13 about 51 MB, NV-23 about 8 MB).

Viewer (`viewer.py`, port 8080, login required):

- `/` lists the events of the last 14 days, newest first.
- `/e/<event id>` shows the event time, status and alerts. It plays only the cameras that have a clip or triggered the event, each with its own "Open in Meraki app" link. The Vision video wall link was removed from this page.
- `/e/<event id>/<camera>.mp4` serves the clip with HTTP range support (needed by iPhone Safari).

## 22. Reliability features added

| Feature | Detail |
|---|---|
| RAM retention | Increased 330 → 600 s so late webhooks (ngrok/internet blips) still find footage |
| Buffer survives restarts | `RuntimeDirectoryPreserve=yes` added to the recorder unit (previously every restart wiped the buffer — verified fixed) |
| Camera monitoring | Telegram warning if a camera has produced no new segment for 60 s, plus a recovery message; 60 s startup grace |
| USB monitoring | Telegram warning if `/mnt/camera-storage` is not mounted; all writes refuse to run unless it is a real mount (fstab uses `nofail`) |
| Archive retention | Every 10 min, event by event, oldest first: 90-day retention, 20 GB free-space floor, 3 GB guard before each save, RAM buffer warning, journald capped. See section 28 |
| Clock at boot | The Pi has no RTC battery and boots with a stale clock; NTP corrected it ~4–5 min forward about 1 min after boot (seen 2026-11-09), which mis-named early segments and caused a false camera warning. The recorder unit now has an `ExecStartPre` that waits up to 120 s for `NTPSynchronized=yes` (records anyway without internet). Verified by reboot: the recorder started 20 s after boot, right after NTP sync |
| Interrupted extraction | Events left in `extracting` are re-queued when the archiver starts; crashes mark the event `failed` and warn |

## 23. Services (all enabled)

| Service | Purpose |
|---|---|
| `surveillance-recorder` | Two-camera RAM recorder |
| `surveillance-webhook` | Meraki webhook + Telegram (127.0.0.1:5001, via ngrok) |
| `surveillance-archiver` | Event extraction, health and disk monitoring |
| `surveillance-viewer` | LAN viewer on port 8080 (gunicorn, not exposed through ngrok) |
| `ngrok` | Public tunnel to port 5001 only |

## 24. Test results 2026-11-09

- Synthetic event (registered from Python against the live buffer): duplicate detection, cross-camera grouping and extraction all worked; clips of 138 s and 140 s decoded with 0 errors.
- Viewer: index and event pages 200, HTTP range requests 206 (required by iPhone Safari), path-traversal attempt 404.
- First real event `20261109-123909` (NV-23 + NV13 grouped): archived as **partial** because the deployment restarts wiped the buffer. This was the expected result, and it confirmed that partial footage is reported.
- Observed webhook delay this time: 48 s and 91 s after `occurredAt`.
- The old webhook log showed 22 earlier notification failures (16 timeouts, 4 network errors, 2 HTTP errors).

## 25. Open items

1. **Real end-to-end check by the user**: trigger motion, then confirm in Telegram that the photo arrives, both links work, and the local page plays the triggering camera's clip on the phone.
2. **Meraki link**: solved (see section 21). Meraki sends no motion end time; `alertData` keys are imageEnabled, imageUrl, imagerId, isMotionRecapSupported, motionDetectorAllowsRecap, motionRecapEnabled, timestamp.
3. **Security**: closed. The Frigate `config.yml` with the plain-text MQTT password was deleted together with Frigate (section 27). That password is still reused as the viewer password (item 4), so change it there.
4. Viewer login: done 2026-11-09, as a **form login with a session cookie** (30 days, HttpOnly, SameSite=Lax, signed with HMAC-SHA-256). HTTP Basic auth was used first but replaced: the company-managed Chrome on the laptop has `BasicAuthOverHttpEnabled=false`, which silently blocks Basic auth on plain HTTP. Credentials are a salted scrypt hash in `~/surveillance/archive/.viewer_auth.json`; the cookie signing key is random, in `.viewer_session_key`. Both files are mode 600 and not in git. Failed logins are delayed 1 s. There is a log-out button on every page. Change the password with `~/surveillance/webhook/.venv/bin/python ~/surveillance/archive/set_viewer_password.py`; this signs out all devices immediately. The current password is reused from the old MQTT config and was shared in chat, so it should be changed. Plain HTTP means anyone capturing traffic on the home Wi-Fi can read the login.
5. The Telegram link uses `raspberry.local` (mDNS via Avahi), so a DHCP reservation is optional. `recorder.local` was considered and not set up.
6. Reboot tests passed on 2026-11-09: a hard power cycle, then a clean reboot. The Pi now runs on **Wi-Fi** (`wlan0`, PI_IP; Ethernet unplugged) and is reachable as `raspberry.local`. All services came back, the USB drive mounted, both cameras recorded, the ngrok public `/health` answered, and Frigate and Mosquitto stayed stopped. Still to test: camera unplugged, internet down.
7. Agent sudo: done 2026-11-09. The user deleted `/etc/sudoers.d/90-alik-agent`, and `sudo -n true` now fails with "a password is required". All services stayed active. The agent's SSH key `example_ssh_key` is still authorized (read-only work and file copies still work; sudo steps need the user). To revoke it, remove its line from `~/.ssh/authorized_keys` on the Pi and delete `~/.ssh/example_ssh_key*` on the Mac.

## 26. Frigate and MQTT stopped (2026-11-09)

- The cameras support only one RTSP client each, so Frigate cannot record alongside the RAM recorder. Decision: keep the custom solution.
- Frigate and Mosquitto are not used by any component. Mosquitto port 1883 was never published outside Docker.
- Both containers were stopped and set to `--restart=no`, so they stay stopped after a reboot. Port 8971 is closed. Nothing was deleted yet.
- Docker stays installed but idle.
- Item 3 above (MQTT password in Frigate `config.yml`) is no longer an active risk while Frigate is unused. The file still exists, so delete it together with the rest when cleaning up. Rotate the password wherever else it may be reused.

Later full removal, if wanted:

```bash
docker rm frigate mosquitto
docker network rm surveillance-net
docker image rm ghcr.io/blakeblackshear/frigate:stable eclipse-mosquitto:2
rm -r ~/surveillance/frigate ~/surveillance/mosquitto ~/surveillance/docker-compose.yml
sudo rm -r /mnt/camera-storage/frigate
```

To restart them instead: `docker start mosquitto frigate`.

## 27. Docker, Frigate and MQTT removed (2026-11-09, supersedes section 26 and section 6)

Removed completely from the Pi:

- Containers `frigate`, `mosquitto` and two `hello-world` test containers; all images; the `surveillance-net` network.
- Packages `docker-ce`, `docker-ce-cli`, `docker-ce-rootless-extras`, `containerd.io`, `docker-buildx-plugin` and `docker-compose-plugin`, plus `/var/lib/docker`, `/var/lib/containerd`, `/etc/docker`, the Docker apt source and keyring, and the `docker` group. Project files were moved from group `docker` to `alik` first.
- `~/surveillance/frigate` (including the config with the plain-text MQTT password), `~/surveillance/mosquitto`, `docker-compose.yml`, `/mnt/camera-storage/frigate` and the empty `/mnt/camera-storage/backups`.
- Test leftovers `recorder-test.log`/`.pid`, the `*.bak-20261109` backups (those versions are in git), `get_chat_id.py` and `setup_telegram.py`. `test_telegram.py` was kept; it contains no hard-coded token.

About 6.7 GB was freed on the SD card (14 GB → 7.1 GB used). Recorder, webhook, archiver, viewer and ngrok were verified still running.

Raspberry Pi OS services (desktop/lightdm, wayvnc, CUPS, Bluetooth, rpcbind/NFS) were deliberately left enabled at the user's choice.

Remaining files on the Pi:

```text
~/surveillance/recorder/recorder.py
~/surveillance/webhook/{app.py, test_telegram.py, telegram_config.json, .webhook_secret, .venv/}
~/surveillance/archive/{events.py, archiver.py, viewer.py, set_viewer_password.py, .viewer_auth.json, .viewer_session_key}
/mnt/camera-storage/events/
```

## 28. Storage overflow protection (2026-11-09)

Measured: 229 GB USB drive with 216 GB free. 33 events used 1.4 GB (average 43 MB, maximum 71 MB), so the estimate is 3–6 GB per day. The RAM buffer `/run` is a 1.6 GB tmpfs at 15% (the recorder keeps 600 s per camera). The journal was 8 MB.

The archiver (`archiver.py`) now treats the USB archive as a ring buffer:

- Every 10 minutes it deletes whole events, oldest first. Events older than `RETAIN_DAYS = 90` are always deleted. Newer events are deleted while free space is under `MIN_FREE_GB = 20`, which can include today's events in an emergency.
- Events in `extracting` are never deleted. Events in `pending` are not deleted for space. Empty day, month and year folders are removed.
- Before each clip is saved, it runs the cleanup again if free space is under 20 GB. If free space is still under `CRITICAL_FREE_GB = 3`, the event is marked failed and a Telegram warning is sent instead of filling the drive.
- If space stays under 20 GB after cleanup, a Telegram warning is sent at most every 6 hours.
- If the RAM buffer goes over `RAM_WARNING_PERCENT = 80`, a Telegram warning is sent, and a recovery message follows when it drops back.
- `pi/systemd/journald-50-surveillance.conf` is installed as `/etc/systemd/journald.conf.d/50-surveillance.conf` with `SystemMaxUse=200M` and `SystemKeepFree=2G`.

Tested on the Pi with synthetic events and simulated low free space. The event past retention was deleted, along with its empty year folder. The oldest finished event was deleted for space. The pending event was kept. All 33 real events were untouched. The synthetic data was removed, and the archiver was restarted and is active.

## 29. Clips follow the whole motion + settings file (2026-11-13) — DEPLOYED in `log` mode

**Deployed 2026-11-13 20:33** with `pi/deploy.sh`. Backup: `~/surveillance/backup-20261113-203257` (roll back with `pi/rollback.sh backup-20261113-203257`).

- All five services are active, webhook `/health` returns 200 and viewer `/login` returns 200.
- The first run could not write the motion log, because `/mnt/camera-storage` is owned by root. `motion-log/` was created with owner `alik` (now part of `deploy.sh`), and write failures are now logged once.
- Measured on the Pi:
  - Keyframe decode: NV13 about 0.32 s per segment (every 2.93 s), NV-23 about 0.16 s (every 4 s).
  - Comparison: 8 ms.
  - Archiver including FFmpeg: about 20% of one core (about 5% of the Pi); load average 0.5.
- First night-time results with the default `changed_percent = 0.5`, no one moving:
  - NV-23 flagged 109 of 158 checks as "motion" (noise of 0.4–1.6%), so its threshold must go up before `mode = "on"`.
  - NV13 showed 0.00% on 149 checks; its sensitivity still needs confirming with a real walk past.

**Walk test 2026-11-13 20:40–20:43 (night)**:

- **Telegram "Clip ready" works.** Event `20261113-204002` (both cameras) got "Clip ready: 1 min 41 s" on messages 2717 and 2718, and event `20261113-204121` (NV13) got "Clip ready: 1 min 17 s". There were no edit errors.
- **NV13 separates motion cleanly.**
  - Empty scene (20:30–20:39): 195 checks, every one 0.00%.
  - Walking (20:40:27–20:43:10): median 1.4%, up to 65%. Single checks dip to 0.15–0.5% when the person stands still.
  - `changed_percent` was set to **0.3** (live reload confirmed in the journal, no restart). Since the clip continues for 60 s after the last hit, an occasional low check doesn't end it.
  - With `mode = "on"`, the walk would have been one continuous clip instead of the two that Meraki's alerts produced.
- **NV-23 does not separate motion yet (night).**
  - Empty scene: median 0.61%, p95 2.14%, max 4.21%.
  - The user's short pass (about 20:40:07–20:40:16, one Meraki alert): 1.7–4.6%.
  - Raising the threshold would miss people. Likely causes are moving vegetation, IR noise or flicker in part of the image.
  - Next: check daytime data. If it's still noisy, options are an exclusion mask for the noisy area, or turning Pi motion off for NV-23 (`changed_percent = 100`) so its clips follow Meraki alerts only.

**2026-11-13 20:47: `mode = "on"`**, decided by the user:

- NV13 uses `changed_percent = 0.3`.
- NV-23 is excluded with `changed_percent = 100` (its clips follow Meraki alerts only, as before). It is still measured and logged, so daytime data can be checked.
- Previous file: `settings.toml.bak` on the Pi.
- Temporary passwordless sudo stays on until NV-23 is sorted out (user's choice).

**2026-11-13 20:57: NV-23 included, recordings limited to 3 parts.** Deployed; backup `backup-20261113-205653`.

- New settings:
  - `[clip] max_parts = 3`: most parts per recording, including the first. 3 × 15 min = 45 min; then recording stops until the next Meraki alert.
  - Per camera `next_parts = true/false`: whether a camera continues with a next part after `max_minutes`.
- `events.continuing_cameras()` decides which cameras go into the next part. A next part is made only if the part number is below `max_parts` and at least one camera of the event has `next_parts = true`.
- The Telegram line gets ", stopped at the maximum length" when a clip was cut at the limit without a next part.
- Live values:
  - NV13: `changed_percent = 0.3`, `next_parts = true`.
  - NV-23: `changed_percent = 3`, `next_parts = false`. Its night noise crosses 3% about once every 1.4 min, so NV-23 recordings will often run to 15 min at night; the user accepted this.
- Tested locally with 8 checks:
  - An NV-23-only event stops at 15 min with the "stopped" line.
  - A both-camera event continues with NV13 only.
  - A chain stops at 3 parts.
  - An invalid `next_parts` value is rejected.

**Scheduled tuning report** (installed 2026-11-13 21:00):

- `motion_report.py` (`--print` = no Telegram) summarizes the last 24 h:
  - Per camera, day (08–16) and night (18–07) scores outside recordings: median, p95, max.
  - Hits per hour at the current threshold, and a suggested threshold (the lowest with ≤ 2 hits per hour).
  - Recordings: count per camera, median and longest length, how many reached max length, next parts, failed/partial.
  - USB free space and RAM buffer use.
  - It changes no settings. Hits outside recordings may include real motion that Meraki did not alert on.
- `surveillance-report.service` (oneshot, user `alik`) and `surveillance-report.timer` (`OnCalendar=2026-11-14 17:00:00`, `Persistent=true`) are installed in `/etc/systemd/system/` and enabled. A test report was sent successfully at 21:00.
- To repeat it later, edit `OnCalendar` (for example `daily` or `Sat 17:00`), then `daemon-reload`. To run it now: `sudo systemctl start surveillance-report.service`.
- Next: the agent reads the 2026-11-14 report (or reruns it with `--print`) and proposes NV13/NV-23 thresholds. Then the user removes temporary sudo.

**Tuning 2026-11-15**, from 42 h of motion log (13.11 20:32 – 15.11 15:00) and 99 recordings since motion mode was turned on:

Hits per hour outside recordings ("single" = isolated check, likely noise; clustered = real or persistent motion):

| Camera, period | 0.3 % | 1 % | 3 % | 4 % | 5 % |
|---|---|---|---|---|---|
| NV13 day (08–16) | 4.6 (0.4 single) | 0.9 | 0.2 | 0.2 | 0.2 |
| NV13 night (18–07) | 1.7 (0.6 single) | 0.5 | 0.2 | 0.2 | 0.1 |
| NV-23 day | 127 (11 single) | 48 | 2.7 | 1.1 | 0.2 |
| NV-23 night | 83 (7 single) | 19 | 2.4 | 1.6 | 1.4 |

- **NV13 keeps 0.3 %.** The picture is clean, and its hits are almost all clustered, meaning real motion.
- **NV-23 goes from 3 % to 4 %.** The picture is busy day and night: clustered hits mean persistent movement such as plants or shadows, not sensor noise. A person at night reached 2.9–4.6 %, so going higher would miss people. The deploy test at 15:08 showed 2.0–4.4 % with nobody there.
- Recording lengths since mode on: 49 under 2 min, 33 of 2–5 min, 9 of 5–10 min, 5 of 10–15 min, 3 at the 15-min cap (all NV-23).
- **Telegram retries added** after 4 "Connection reset by peer" failures of the "clip is ready" edit:
  - `events._telegram_call` makes 3 attempts with 5 s / 10 s waits. A timed-out send is not retried, to avoid duplicate messages; edits are retried even after a timeout. HTTP errors are not retried.
  - The webhook's `telegram_request` makes 2 attempts with a 3 s wait. A timeout is not retried.
  - Tested locally with simulated errors (5 checks).
- Deployed 15:08; backup `backup-20261115-150824`; `settings.toml.bak` holds the previous settings.

**Late Meraki webhooks (open issue):**

- 295 alerts; delay from `occurredAt` to receipt: median 80 s, p90 126 s, p95 535 s, max 1214 s.
- 14 alerts arrived more than 600 s late, mostly one incident on 14.11 at 20:36–20:43, when delays were 1000–1214 s.
- Those footage windows had already left the 600 s RAM buffer, which gave 3 partial events and 1 failed (`20261114-203756`, footage missing).
- The buffer currently uses about 150 MB per 600 s in daytime. `/run` is 1.6 GB (18 % used); `/dev/shm` is 4 GB (empty); 6.9 GB RAM is available.
- Fix option, not done yet: move the buffer to a larger tmpfs and raise `RETENTION` to about 25 min.

Problem: clips stopped 60 s after the last Meraki alert, because Meraki sends no further alerts while motion continues.

Decision: the archiver checks the RAM segments for motion itself (option 1), copies each segment to USB as it completes, and joins them at the end. Re-analysing and appending to the saved MP4 (option 2) was rejected: an MP4 can't be appended to without rewriting it, and the RAM buffer already holds 10 min, so no time pressure exists.

How it works:

- **Motion check** (`MotionMonitor` in `archiver.py`): for every new completed segment, FFmpeg decodes only the first picture (`-skip_frame nokey`), scaled to 320×180 grayscale, under `nice`. It is compared with the previous segment's picture, one comparison every 3–4 s per camera. Score = percent of pixels whose brightness changed by more than `pixel_delta`, after removing the overall brightness shift. At or above `changed_percent` it counts as motion; at or above `ignore_above_percent` it counts as a lighting change (day/night switch, headlights). The Pi 5 has no H.264 hardware decoder, which is why only keyframes are decoded. The comparison takes about 3 ms on the Mac (estimated 15 ms on the Pi).
- **Motion log**: one CSV line per analysed segment in `/mnt/camera-storage/motion-log/YYYY-MM-DD.csv` (local time, camera, changed percent, brightness shift, result `motion`/`light`/`-`), kept 14 days. It is used to tune sensitivity.
- **Extension** (mode `on`): motion on a triggered camera sets `motion_until` in `event.json`. The clip ends `post_seconds` after the last motion, alert or Pi motion. Extraction also waits until the motion check has covered the window end.
- **Long events**: a clip is limited to `max_minutes`. When it is cut while motion continues, a **continuation event** starts exactly at the cut. It has the fields `clip_start`, `carry_until`, `parent`, `root` and `part`, and the parent gets `continues_in`. This repeats as long as motion continues.
- **Copy to USB while pending**: completed segments of pending events are copied to `<event>/.segments/<camera>/`. Extraction joins the USB copies and the RAM segments, then deletes `.segments`. RAM use is unchanged (the recorder still keeps 600 s), and clips can be longer than the RAM buffer. Copying is skipped below 3 GB free.
- **Telegram "Clip ready"**: the webhook now stores the alert's Telegram `message_id`, kind and caption in the alert (`telegram`). After extraction the archiver edits that message (`editMessageCaption` or `editMessageText`) and appends `The clip is ready: 4 min 20 s`. It adds `(partial)` or `The clip was not saved` when relevant, and `, motion continues` if a continuation follows. Continuation clips add `Clip 2 is ready: … | Local video` to the original message.
- **Viewer**: the list shows clip length; the event page shows "Pi saw motion until …" and previous/next clip links. Meraki app links of continuation clips point at the clip start.

**Settings file** `~/surveillance/archive/settings.toml` (repo: `pi/surveillance/archive/settings.toml`). Re-read automatically when changed, by the webhook, archiver and viewer. Invalid values keep the previous settings and send a Telegram warning. Every change is logged in the archiver journal.

| Setting | Default | Meaning |
|---|---|---|
| `[clip] pre_seconds` | 10 | video before the first alert (0–120) |
| `[clip] post_seconds` | 60 | video after the motion ends; also the "no motion" wait (5–600) |
| `[clip] max_minutes` | 15 | longest single clip; longer motion continues in a new clip (1–60) |
| `[motion] mode` | `"log"` | `off` = Meraki alerts only, `log` = measure and log only, `on` = extend clips |
| `[motion] ignore_above_percent` | 60 | larger changes are treated as lighting changes |
| `[motion.nv13]` / `[motion.nm23]` `changed_percent` | 0.5 | percent of the picture that must change; lower is more sensitive |
| `[motion.nv13]` / `[motion.nm23]` `pixel_delta` | 25 | brightness change (0–255) that counts as a changed pixel; lower is more sensitive |
| `[storage] retain_days` | 90 | event retention |
| `[storage] min_free_gb` | 20 | the oldest events are deleted below this |

Plan agreed with the user: run 1 day in `log` mode, tune the thresholds per camera from the motion log (day and night), then switch to `on`. The maximum clip length is 15 min.

Tested locally (Python 3.13, fake archive and fake segments, FFmpeg simulated), 26 checks passed:

- Settings: loading, bad file kept and reported, live changes.
- Clip window: 10/60 s, motion extension, the cap with chained continuations, log mode not extending.
- Motion score: brightness shift ignored, a 40×30 px object gives 2.08 %.
- Motion monitor and CSV log; segment copy to USB and contiguous segments.
- Telegram "Clip ready" lines.

### Deployment runbook (prepared 2026-11-13; the Pi was not reachable, user away)

Tools in the repo:

- `pi/deploy.sh`: runs from the Mac. It does everything; `--check` stops after the first three steps and changes nothing.
  1. Preflight: SSH, passwordless sudo, `tomllib` in both Pythons, disk space, services.
  2. Copies the files to `/tmp/deploy-<stamp>` on the Pi and compiles them.
  3. Runs `check_motion.py` on the real RAM segments; it aborts if keyframe decoding fails.
  4. Backs up the live files to `~/surveillance/backup-<stamp>/`.
  5. Installs the files. An existing `settings.toml` is never overwritten.
  6. Restarts the archiver, webhook and viewer, then verifies: services, `/health`, `/login`, journal and motion log.
- `pi/rollback.sh backup-<stamp>`: restores the backup and restarts the three services.
- `pi/surveillance/archive/check_motion.py`: run on the Pi to see the decode time and the change between consecutive segments per camera. It helps choose `changed_percent` and changes nothing.

Steps when the Pi is reachable at home:

1. The user re-enables temporary sudo on the Pi:
   `echo 'alik ALL=(ALL) NOPASSWD: ALL' | sudo tee /etc/sudoers.d/90-alik-agent >/dev/null && sudo chmod 440 /etc/sudoers.d/90-alik-agent && sudo visudo -c`
2. The agent runs `pi/deploy.sh --check`, then `pi/deploy.sh`.
3. Real Meraki alert test. Check:
   - The Telegram alert arrives.
   - About 70 s after the motion ends, the same message gains a "Clip ready" line.
   - The viewer shows the clip length.
   - The motion log CSV grows.
4. After about a day in `log` mode, tune `changed_percent` and `pixel_delta` per camera from `/mnt/camera-storage/motion-log/*.csv`, separately for day and night, then set `mode = "on"`.
5. Test a long walk-around (over 2 min) to confirm the clip follows the motion, then one longer than `max_minutes` (or temporarily set `max_minutes = 2`) to confirm the continuation clip.
6. The user removes sudo again: `sudo rm /etc/sudoers.d/90-alik-agent`.

---

**End of current hand-off update.**
