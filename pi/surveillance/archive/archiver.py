#!/usr/bin/env python3
"""Copies event footage from the RAM buffer to the USB archive.

Also watches recorder health and archive disk space, and reports
problems to Telegram.
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import shutil
import signal
import subprocess
import time

import events
from events import (
    BUFFER, CAMERAS, LOCAL_TZ, STORAGE_MOUNT,
    iso, local_text, parse_utc, utc_now,
)

CHECK_INTERVAL = 5
COVERAGE_TOLERANCE = 2
MAX_SEGMENT_SECONDS = 10
READY_WAIT_SECONDS = 60
FFMPEG_TIMEOUT = 180

STALE_SECONDS = 60
HEALTH_INTERVAL = 30

RETAIN_DAYS = 90
MIN_FREE_GB = 20
CRITICAL_FREE_GB = 3
CLEANUP_INTERVAL = 600
DISK_WARNING_REPEAT = 6 * 3600
RAM_WARNING_PERCENT = 80

running = True


def log(message):
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    print(f"{stamp} {message}", flush=True)


def notify(text):
    try:
        events.telegram_text(text)
    except Exception as error:
        log(f"Telegram warning failed: {type(error).__name__}: {error}")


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


def extract_camera(camera, window_start, window_end, folder):
    segments = completed_segments(camera)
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


def claim_due_events(now):
    due = []

    with events.archive_lock():
        for event in events.recent_events(now, days=2):
            if event["status"] != "pending":
                continue

            if now < parse_utc(event["extract_after"]):
                continue

            cameras = events.triggered_cameras(event)

            if not footage_ready(cameras, parse_utc(event["window_end"]), now):
                continue

            event["status"] = "extracting"
            events.save_event(event)
            due.append(event["id"])

    return due


def process_event(event_id):
    event = events.load_event(event_id)
    folder = events.event_dir(event_id)
    window_start = parse_utc(event["window_start"])
    window_end = parse_utc(event["window_end"])

    clips = {
        camera: extract_camera(camera, window_start, window_end, folder)
        for camera in events.triggered_cameras(event)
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

    log(f"{event_id}: {status} " + ", ".join(
        f"{camera}={clip['status']}" for camera, clip in clips.items()
    ))

    if status != "done":
        lines = [f"Event {event_id}: video archive {status.upper()}"]

        for camera, clip in clips.items():
            if clip["status"] != "ok":
                lines.append(
                    f"{CAMERAS[camera]}: {clip['status']} - "
                    + "; ".join(clip.get("issues") or ["unknown problem"])
                )

        notify("\n".join(lines))


def fail_event(event_id, error):
    detail = f"{type(error).__name__}: {error}"
    log(f"{event_id}: extraction crashed: {detail}")

    try:
        with events.archive_lock():
            event = events.load_event(event_id)
            event["status"] = "failed"
            event["error"] = detail
            events.save_event(event)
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
        cutoff = datetime.now(LOCAL_TZ) - timedelta(days=RETAIN_DAYS)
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
            elif free_gb() < MIN_FREE_GB:
                reason = "low disk space"
            else:
                break

            if not remove_event(folder, protect_pending=reason == "low disk space"):
                continue

            removed[reason] += 1

        for reason, count in removed.items():
            if count:
                log(f"archive cleanup: removed {count} event(s) ({reason})")

        free = free_gb()

        if free < MIN_FREE_GB and now - self.last_disk_warning > DISK_WARNING_REPEAT:
            self.last_disk_warning = now
            notify(
                f"WARNING: only {free:.1f} GB free on the USB archive "
                f"after cleanup (minimum {MIN_FREE_GB} GB)."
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
    last_health = 0.0

    if health.check_storage():
        reset_interrupted()

    while running:
        try:
            if time.time() - last_health >= HEALTH_INTERVAL:
                last_health = time.time()
                health.check_cameras()
                health.check_ram_buffer()

                if health.check_storage():
                    health.cleanup_archive()

            if not health.storage_down:
                for event_id in claim_due_events(utc_now()):
                    if free_gb() < MIN_FREE_GB:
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
