#!/usr/bin/env python3
"""Copies event footage from the RAM buffer to the USB archive.

While an event is pending, its segments are copied to the event folder on
USB as they complete, so a clip can be longer than the RAM buffer. With
motion mode "on" (settings.toml), the Pi's own motion check extends the
clip until no motion is seen for post_seconds; clips longer than
max_minutes continue in a new event.

Also watches recorder health and archive disk space, and reports
problems to Telegram.
"""

from datetime import datetime, timedelta, timezone
import html
import os
import shutil
import signal
import subprocess
import time

import events
from events import (
    BUFFER, CAMERAS, LOCAL_TZ, STORAGE_MOUNT, VIEWER_BASE_URL,
    iso, local_text, parse_utc, utc_now,
)

CHECK_INTERVAL = 5
COVERAGE_TOLERANCE = 2
MAX_SEGMENT_SECONDS = 10
READY_WAIT_SECONDS = 60
FFMPEG_TIMEOUT = 600
STAGING = ".segments"

STALE_SECONDS = 60
HEALTH_INTERVAL = 30

CRITICAL_FREE_GB = 3
CLEANUP_INTERVAL = 600
DISK_WARNING_REPEAT = 6 * 3600
RAM_WARNING_PERCENT = 80

MOTION_LOG = STORAGE_MOUNT / "motion-log"
MOTION_LOG_DAYS = 14
MOTION_WIDTH, MOTION_HEIGHT = 320, 180
MOTION_BACKFILL_SECONDS = 300
MOTION_BATCH = 20
MOTION_MEMORY_SECONDS = 3600

running = True


def log(message):
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    print(f"{stamp} {message}", flush=True)


def notify(text):
    try:
        events.telegram_text(text)
    except Exception as error:
        log(f"Telegram warning failed: {type(error).__name__}: {error}")


def duration_text(seconds):
    seconds = int(round(seconds))

    if seconds < 60:
        return f"{seconds} s"

    return f"{seconds // 60} min {seconds % 60} s"


def segment_start(path):
    try:
        stamp = path.stem.split("-", 1)[1]
        return datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(
            tzinfo=timezone.utc
        )
    except (IndexError, ValueError):
        return None


def completed_segments(camera):
    """(start, end, path) for every segment except the newest, active one."""
    found = []

    for path in (BUFFER / camera).glob(f"{camera}-*.ts"):
        start = segment_start(path)

        if start is not None:
            found.append((start, path))

    found.sort()

    return [
        (start, found[index + 1][0], path)
        for index, (start, path) in enumerate(found[:-1])
    ]


def known_segments(camera, folder):
    """Completed segments from the event's USB copy and the RAM buffer."""
    ram = completed_segments(camera)
    ends = {path.name: end for _, end, path in ram}
    paths = {path.name: path for _, _, path in ram}
    staged = folder / STAGING / camera

    if staged.is_dir():
        for path in staged.glob(f"{camera}-*.ts"):
            paths[path.name] = path

    found = sorted(
        (segment_start(path), path) for path in paths.values()
        if segment_start(path) is not None
    )
    segments = []

    for index, (start, path) in enumerate(found):
        if index + 1 < len(found):
            end = found[index + 1][0]
        elif path.name in ends:
            end = ends[path.name]
        else:
            continue

        segments.append((start, end, path))

    return segments


def stage_segments(event_id, cameras, window_start, window_end):
    """Copy completed segments of a pending event from RAM to its USB folder."""
    if free_gb() < CRITICAL_FREE_GB:
        return

    folder = events.event_dir(event_id) / STAGING

    for camera in cameras:
        target = folder / camera

        for start, end, path in completed_segments(camera):
            if end <= window_start or start >= window_end:
                continue

            destination = target / path.name

            if destination.exists():
                continue

            target.mkdir(parents=True, exist_ok=True)
            tmp = target / f".{path.name}.tmp"

            try:
                shutil.copyfile(path, tmp)
                os.replace(tmp, destination)
            except FileNotFoundError:
                tmp.unlink(missing_ok=True)


def keyframe(path):
    """First picture of a segment as small grayscale bytes, or None."""
    command = [
        "nice", "-n", "10", "/usr/bin/ffmpeg", "-nostdin", "-hide_banner",
        "-loglevel", "error", "-skip_frame", "nokey", "-i", str(path),
        "-frames:v", "1",
        "-vf", f"scale={MOTION_WIDTH}:{MOTION_HEIGHT},format=gray",
        "-f", "rawvideo", "-",
    ]

    try:
        result = subprocess.run(command, capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        return None

    if len(result.stdout) != MOTION_WIDTH * MOTION_HEIGHT:
        return None

    return result.stdout


def frame_change(before, after, pixel_delta):
    """Percent of pixels that changed, ignoring an overall brightness shift."""
    count = len(before)
    shift = (sum(after) - sum(before)) / count
    changed = sum(
        1 for old, new in zip(before, after) if abs(new - old - shift) > pixel_delta
    )
    return 100 * changed / count, shift


class MotionMonitor:
    """Compares the first picture of each new segment with the previous one."""

    def __init__(self):
        self.done = {camera: None for camera in CAMERAS}
        self.analysed_until = {camera: None for camera in CAMERAS}
        self.previous = {camera: None for camera in CAMERAS}
        self.moving = {camera: [] for camera in CAMERAS}

    def run(self, now):
        current = events.settings()

        if current["motion_mode"] == "off":
            return

        for camera in CAMERAS:
            segments = completed_segments(camera)

            if self.done[camera] is None:
                horizon = now - timedelta(seconds=MOTION_BACKFILL_SECONDS)
                todo = [segment for segment in segments if segment[0] >= horizon]
            else:
                todo = [segment for segment in segments if segment[0] > self.done[camera]]

            for segment in todo[:MOTION_BATCH]:
                self.analyse(camera, *segment, current)

            cutoff = now - timedelta(seconds=MOTION_MEMORY_SECONDS)
            self.moving[camera] = [start for start in self.moving[camera] if start > cutoff]

    def analyse(self, camera, start, end, path, current):
        frame = keyframe(path)
        previous = self.previous[camera]
        self.done[camera] = start
        self.analysed_until[camera] = end
        self.previous[camera] = (start, frame) if frame else None

        if not frame or not previous:
            return

        gap = (start - previous[0]).total_seconds()

        if gap > MAX_SEGMENT_SECONDS:
            return

        sensitivity = current["cameras"][camera]
        changed, shift = frame_change(previous[1], frame, sensitivity["pixel_delta"])
        lighting = changed >= current["ignore_above_percent"]
        moving = not lighting and changed >= sensitivity["changed_percent"]

        if moving:
            self.moving[camera].append(start)

        write_motion_log(start, camera, changed, shift, lighting, moving)

    def latest(self, cameras, after, until):
        """Newest motion time in (after, until] on any of `cameras`."""
        found = [
            start for camera in cameras for start in self.moving[camera]
            if after < start <= until
        ]
        return max(found, default=None)

    def caught_up(self, cameras, moment):
        return all(
            self.analysed_until[camera] and self.analysed_until[camera] >= moment
            for camera in cameras
        )


def write_motion_log(start, camera, changed, shift, lighting, moving):
    """One CSV line per analysed segment, for tuning settings.toml."""
    try:
        MOTION_LOG.mkdir(exist_ok=True)
        day = start.astimezone(LOCAL_TZ).strftime("%Y-%m-%d")
        path = MOTION_LOG / f"{day}.csv"
        new = not path.exists()

        with open(path, "a") as handle:
            if new:
                handle.write("local_time,camera,changed_percent,brightness_shift,result\n")

            result = "light" if lighting else "motion" if moving else "-"
            handle.write(
                f"{local_text(start)},{camera},{changed:.2f},{shift:.1f},{result}\n"
            )

        write_motion_log.failing = False
    except OSError as error:
        if not getattr(write_motion_log, "failing", False):
            log(f"motion log write failed: {error}")

        write_motion_log.failing = True


def extract_camera(camera, window_start, window_end, folder):
    segments = known_segments(camera, folder)
    chosen = [
        segment for segment in segments
        if segment[0] < window_end and segment[1] > window_start
    ]

    if not chosen:
        oldest = segments[0][0] if segments else None
        return {
            "status": "missing",
            "issues": [
                "no footage in RAM buffer for this window"
                + (f" (oldest segment {iso(oldest)})" if oldest else "")
            ],
        }

    issues = []
    covered_start = chosen[0][0]
    covered_end = chosen[-1][1]
    tolerance = timedelta(seconds=COVERAGE_TOLERANCE)

    if covered_start > window_start + tolerance:
        late = (covered_start - window_start).total_seconds()
        issues.append(f"starts {late:.0f}s after the requested start")

    if covered_end < window_end - tolerance:
        early = (window_end - covered_end).total_seconds()
        issues.append(f"ends {early:.0f}s before the requested end")

    for start, end, _ in chosen:
        length = (end - start).total_seconds()

        if length > MAX_SEGMENT_SECONDS:
            issues.append(f"possible gap of ~{length:.0f}s at {iso(start)}")

    list_file = folder / f".{camera}.txt"
    part_file = folder / f".{camera}.part.mp4"
    final_file = folder / f"{camera}.mp4"

    list_file.write_text(
        "".join(f"file '{path}'\n" for _, _, path in chosen)
    )

    command = [
        "/usr/bin/ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-y", "-f", "concat", "-safe", "0", "-i", str(list_file),
        "-map", "0:v:0", "-c", "copy", "-movflags", "+faststart",
        str(part_file),
    ]

    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=FFMPEG_TIMEOUT
        )
    except subprocess.TimeoutExpired:
        part_file.unlink(missing_ok=True)
        return {"status": "failed", "issues": ["ffmpeg timed out"]}
    finally:
        list_file.unlink(missing_ok=True)

    if result.returncode != 0 or not part_file.exists():
        part_file.unlink(missing_ok=True)
        detail = (result.stderr or "").strip().splitlines()[-1:] or ["no output"]
        return {"status": "failed", "issues": [f"ffmpeg failed: {detail[0]}"]}

    os.replace(part_file, final_file)

    return {
        "status": "partial" if issues else "ok",
        "file": final_file.name,
        "start": iso(covered_start),
        "end": iso(covered_end),
        "seconds": round((covered_end - covered_start).total_seconds(), 1),
        "segments": len(chosen),
        "bytes": final_file.stat().st_size,
        "issues": issues,
    }


def footage_ready(cameras, window_end, now):
    """True once every camera has a completed segment past the window."""
    if now > window_end + timedelta(seconds=READY_WAIT_SECONDS):
        return True

    for camera in cameras:
        segments = completed_segments(camera)

        if not segments or segments[-1][1] < window_end:
            return False

    return True


def track_pending(now, motion):
    """Extend pending events with Pi motion, then copy their segments to USB."""
    mode = events.settings()["motion_mode"]
    staging = []

    with events.archive_lock():
        for event in events.recent_events(now, days=2):
            if event["status"] != "pending":
                continue

            cameras = events.triggered_cameras(event)

            if mode != "off":
                since = parse_utc(event.get("motion_until") or event["first_occurred"])
                latest = motion.latest(cameras, since, parse_utc(event["window_end"]))

                if latest:
                    old_end = event["window_end"]
                    event["motion_until"] = iso(latest)
                    events.update_window(event)
                    events.save_event(event)

                    if event["window_end"] != old_end:
                        log(
                            f"{event['id']}: motion at {local_text(latest)}, "
                            f"clip now ends {local_text(parse_utc(event['window_end']))}"
                        )
                    else:
                        log(f"{event['id']}: motion at {local_text(latest)} ({mode} mode)")

            staging.append((
                event["id"], cameras,
                parse_utc(event["window_start"]), parse_utc(event["window_end"]),
            ))

    for item in staging:
        stage_segments(*item)


def claim_due_events(now, motion):
    due = []
    wait_for_motion = events.settings()["motion_mode"] == "on"

    with events.archive_lock():
        for event in events.recent_events(now, days=2):
            if event["status"] != "pending":
                continue

            if now < parse_utc(event["extract_after"]):
                continue

            cameras = events.triggered_cameras(event)
            window_end = parse_utc(event["window_end"])

            if not footage_ready(cameras, window_end, now):
                continue

            late = now > window_end + timedelta(seconds=READY_WAIT_SECONDS)

            if wait_for_motion and not late and not motion.caught_up(cameras, window_end):
                continue

            event["status"] = "extracting"

            if events.needs_continuation(event):
                child = events.new_continuation(event)
                log(f"{event['id']}: reached max clip length, continues in {child['id']}")

            events.save_event(event)
            due.append(event["id"])

    return due


def process_event(event_id):
    event = events.load_event(event_id)
    folder = events.event_dir(event_id)
    window_start = parse_utc(event["window_start"])
    window_end = parse_utc(event["window_end"])
    cameras = events.triggered_cameras(event)

    stage_segments(event_id, cameras, window_start, window_end)

    clips = {
        camera: extract_camera(camera, window_start, window_end, folder)
        for camera in cameras
    }

    states = {clip["status"] for clip in clips.values()}

    if states == {"ok"}:
        status = "done"
    elif "ok" in states or "partial" in states:
        status = "partial"
    else:
        status = "failed"

    with events.archive_lock():
        event = events.load_event(event_id)
        event["clips"] = clips
        event["status"] = status
        event["archived_at"] = iso(utc_now())
        events.save_event(event)

    shutil.rmtree(folder / STAGING, ignore_errors=True)

    log(f"{event_id}: {status} " + ", ".join(
        f"{camera}={clip['status']}" for camera, clip in clips.items()
    ))

    try:
        announce_clip(event)
    except Exception as error:
        log(f"{event_id}: clip announcement failed: {type(error).__name__}: {error}")

    if status != "done":
        lines = [f"Event {event_id}: video archive {status.upper()}"]

        for camera, clip in clips.items():
            if clip["status"] != "ok":
                lines.append(
                    f"{CAMERAS[camera]}: {clip['status']} - "
                    + "; ".join(clip.get("issues") or ["unknown problem"])
                )

        notify("\n".join(lines))


def clip_line(event):
    part = event.get("part", 1)
    seconds = max((clip.get("seconds") or 0 for clip in event["clips"].values()), default=0)
    name = "The clip" if part == 1 else f"Clip {part}"

    if event["status"] == "failed":
        line = f"{name} was not saved"
    else:
        line = f"{name} is ready: {duration_text(seconds)}"

        if event["status"] == "partial":
            line += " (partial)"

    if event.get("continues_in"):
        line += ", motion continues"
    elif event.get("wanted_end") and (
        parse_utc(event["wanted_end"]) - parse_utc(event["window_end"])
    ).total_seconds() > events.MIN_CONTINUATION_SECONDS:
        line += ", stopped at the maximum length"

    if part > 1:
        url = html.escape(f"{VIEWER_BASE_URL}/e/{event['id']}")
        line += f' | <a href="{url}">Local video</a>'

    return line


def announce_clip(event):
    """Add a "Clip ready" line to the event's Telegram alert message(s)."""
    line = clip_line(event)
    root_id = event.get("root") or event["id"]

    with events.archive_lock():
        root = events.load_event(root_id)
        root.setdefault("clip_lines", []).append(line)
        events.save_event(root)

    targets = [(alert["telegram"], root["clip_lines"]) for alert in root["alerts"]
               if alert.get("telegram")]

    if root_id != event["id"]:
        targets += [(alert["telegram"], [line]) for alert in event["alerts"]
                    if alert.get("telegram")]

    for message, lines in targets:
        try:
            events.telegram_append(message, lines)
        except Exception as error:
            log(f"{event['id']}: Telegram edit failed: {type(error).__name__}: {error}")


def fail_event(event_id, error):
    detail = f"{type(error).__name__}: {error}"
    log(f"{event_id}: extraction crashed: {detail}")

    try:
        with events.archive_lock():
            event = events.load_event(event_id)
            event["status"] = "failed"
            event["error"] = detail
            events.save_event(event)

        shutil.rmtree(events.event_dir(event_id) / STAGING, ignore_errors=True)
    except Exception as save_error:
        log(f"{event_id}: could not record failure: {save_error}")

    notify(f"Event {event_id}: video archive FAILED ({detail})")


def reset_interrupted():
    with events.archive_lock():
        for event in events.recent_events(utc_now(), days=2):
            if event["status"] == "extracting":
                event["status"] = "pending"
                events.save_event(event)
                log(f"{event['id']}: re-queued after interrupted extraction")


class Health:
    def __init__(self):
        self.camera_down = {camera: False for camera in CAMERAS}
        self.storage_down = False
        self.last_disk_warning = 0.0
        self.last_cleanup = 0.0
        self.ram_full = False
        self.started = time.time()
        self.settings_error = None
        self.settings_seen = None

    def check_settings(self):
        current = events.settings()
        error = events.settings_error()

        if error != self.settings_error:
            self.settings_error = error

            if error:
                log(f"settings.toml error: {error}")
                notify(
                    f"WARNING: settings.toml has an error ({error}). "
                    "The previous settings stay in use."
                )
            else:
                log("settings.toml error fixed")

        if current != self.settings_seen:
            self.settings_seen = current
            log(
                f"settings: before {current['pre_seconds']}s, after "
                f"{current['post_seconds']}s, max {current['max_seconds'] / 60:g} min "
                f"x {current['max_parts']} parts, "
                f"motion {current['motion_mode']}, cameras {current['cameras']}"
            )

    def check_cameras(self):
        now = time.time()

        if now - self.started < STALE_SECONDS:
            return

        for camera, name in CAMERAS.items():
            files = list((BUFFER / camera).glob(f"{camera}-*.ts"))
            newest = max((f.stat().st_mtime for f in files), default=0)
            age = now - newest
            down = age > STALE_SECONDS

            if down and not self.camera_down[camera]:
                since = (
                    f"{age:.0f}s" if newest else "no segments in RAM buffer"
                )
                log(f"{camera}: no new video ({since})")
                notify(
                    f"WARNING: {name} is not recording "
                    f"(no new video: {since}). "
                    "Motion events will have no footage from this camera."
                )
            elif not down and self.camera_down[camera]:
                log(f"{camera}: recording again")
                notify(f"OK: {name} is recording again.")

            self.camera_down[camera] = down

    def check_storage(self):
        mounted = os.path.ismount(STORAGE_MOUNT)

        if not mounted and not self.storage_down:
            log("USB storage is not mounted")
            notify(
                f"WARNING: USB storage {STORAGE_MOUNT} is not mounted. "
                "Event clips cannot be saved."
            )
        elif mounted and self.storage_down:
            notify("OK: USB storage is mounted again.")

        self.storage_down = not mounted
        return mounted

    def cleanup_archive(self, force=False):
        """Ring buffer: drop events past retention, then oldest while space is low."""
        now = time.time()

        if not force and now - self.last_cleanup < CLEANUP_INTERVAL:
            return

        self.last_cleanup = now
        current = events.settings()
        min_free = current["min_free_gb"]
        cutoff = datetime.now(LOCAL_TZ) - timedelta(days=current["retain_days"])
        removed = {"older than retention": 0, "low disk space": 0}

        for folder in events_oldest_first():
            try:
                started = datetime.strptime(folder.name[:15], "%Y%m%d-%H%M%S").replace(
                    tzinfo=LOCAL_TZ
                )
            except ValueError:
                continue

            if started < cutoff:
                reason = "older than retention"
            elif free_gb() < min_free:
                reason = "low disk space"
            else:
                break

            if not remove_event(folder, protect_pending=reason == "low disk space"):
                continue

            removed[reason] += 1

        for reason, count in removed.items():
            if count:
                log(f"archive cleanup: removed {count} event(s) ({reason})")

        cleanup_motion_log()
        free = free_gb()

        if free < min_free and now - self.last_disk_warning > DISK_WARNING_REPEAT:
            self.last_disk_warning = now
            notify(
                f"WARNING: only {free:.1f} GB free on the USB archive "
                f"after cleanup (minimum {min_free} GB)."
            )

    def check_ram_buffer(self):
        usage = shutil.disk_usage(BUFFER)
        percent = 100 * usage.used / usage.total
        full = percent > RAM_WARNING_PERCENT

        if full and not self.ram_full:
            log(f"RAM buffer {percent:.0f}% full")
            notify(
                f"WARNING: RAM buffer {BUFFER} is {percent:.0f}% full. "
                "The recorder's cleanup may have stopped; check "
                "surveillance-recorder."
            )
        elif not full and self.ram_full:
            notify(f"OK: RAM buffer back to {percent:.0f}%.")

        self.ram_full = full


def events_oldest_first():
    for day in events.day_dirs(newest_first=False):
        for folder in sorted(day.iterdir()):
            if events.EVENT_ID_RE.match(folder.name):
                yield folder


def remove_event(folder, protect_pending):
    with events.archive_lock():
        try:
            status = events.load_event(folder.name)["status"]
        except (OSError, ValueError, KeyError):
            status = None

        if status == "extracting" or (protect_pending and status == "pending"):
            return False

        shutil.rmtree(folder, ignore_errors=True)

        for parent in (folder.parent, folder.parent.parent, folder.parent.parent.parent):
            try:
                parent.rmdir()
            except OSError:
                break

    return True


def cleanup_motion_log():
    cutoff = (datetime.now(LOCAL_TZ) - timedelta(days=MOTION_LOG_DAYS)).strftime("%Y-%m-%d")

    for path in MOTION_LOG.glob("*.csv"):
        if path.stem < cutoff:
            path.unlink(missing_ok=True)


def free_gb():
    return shutil.disk_usage(STORAGE_MOUNT).free / 1e9


def handle_signal(signum, frame):
    global running
    running = False
    log(f"shutdown signal received: {signum}")


def main():
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    log("Event archiver starting")
    health = Health()
    motion = MotionMonitor()
    last_health = 0.0

    if health.check_storage():
        reset_interrupted()

    while running:
        try:
            health.check_settings()
            motion.run(utc_now())

            if time.time() - last_health >= HEALTH_INTERVAL:
                last_health = time.time()
                health.check_cameras()
                health.check_ram_buffer()

                if health.check_storage():
                    health.cleanup_archive()

            if not health.storage_down:
                track_pending(utc_now(), motion)

                for event_id in claim_due_events(utc_now(), motion):
                    if free_gb() < events.settings()["min_free_gb"]:
                        health.cleanup_archive(force=True)

                    if free_gb() < CRITICAL_FREE_GB:
                        fail_event(event_id, RuntimeError(
                            f"USB archive full ({free_gb():.1f} GB free); clip not saved"
                        ))
                        continue

                    try:
                        process_event(event_id)
                    except Exception as error:
                        fail_event(event_id, error)

        except Exception as error:
            log(f"archiver error: {type(error).__name__}: {error}")

        time.sleep(CHECK_INTERVAL)

    log("Event archiver stopped")


if __name__ == "__main__":
    main()
