#!/usr/bin/env python3

from datetime import datetime, timezone
from pathlib import Path
import os
import signal
import subprocess
import time

BUFFER = Path("/run/surveillance-buffer")
RETENTION = 600
CHECK_INTERVAL = 5
STALL_TIMEOUT = 35
RESTART_DELAY = 5

CAMERAS = {
    "nv13": "rtsp://CAMERA_1_IP:9000/live",
    "nm23": "rtsp://CAMERA_2_IP:9000/live",
}

running = True
states = {}


def log(message):
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    print(f"{stamp} {message}", flush=True)


def segment_time(path):
    try:
        stamp = path.stem.split("-", 1)[1]
        return datetime.strptime(
            stamp, "%Y%m%dT%H%M%SZ"
        ).replace(tzinfo=timezone.utc).timestamp()
    except (IndexError, ValueError):
        return None


def segments_for(camera):
    folder = BUFFER / camera
    return sorted(
        (p for p in folder.glob(f"{camera}-*.ts")
         if segment_time(p) is not None),
        key=lambda p: segment_time(p),
    )


def cleanup():
    cutoff = time.time() - RETENTION

    for camera in CAMERAS:
        files = segments_for(camera)

        if not files:
            continue

        # Never delete the newest, potentially active segment.
        for path in files[:-1]:
            started = segment_time(path)

            if started is not None and started < cutoff:
                try:
                    path.unlink()
                    log(f"{camera}: expired {path.name}")
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    log(f"{camera}: cleanup error: {exc}")


def command_for(camera, url):
    output = BUFFER / camera / f"{camera}-%Y%m%dT%H%M%SZ.ts"

    return [
        "/usr/bin/ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel", "fatal",
        "-rtsp_transport", "tcp",
        "-i", url,
        "-an",
        "-map", "0:v:0",
        "-c", "copy",
        "-f", "segment",
        "-segment_time", "2",
        "-strftime", "1",
        "-reset_timestamps", "1",
        str(output),
    ]


def start_camera(camera, url):
    env = os.environ.copy()
    env["TZ"] = "UTC"

    proc = subprocess.Popen(
        command_for(camera, url),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    now = time.monotonic()

    states[camera] = {
        "proc": proc,
        "last_file": None,
        "last_activity": now,
        "restart_after": 0,
    }

    log(f"{camera}: FFmpeg started, PID {proc.pid}")


def stop_camera(camera, reason):
    state = states.get(camera)

    if not state:
        return

    proc = state["proc"]

    if proc is not None and proc.poll() is None:
        log(f"{camera}: stopping: {reason}")
        proc.terminate()

        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    state["proc"] = None
    state["restart_after"] = time.monotonic() + RESTART_DELAY


def handle_signal(signum, frame):
    global running
    running = False
    log(f"shutdown signal received: {signum}")


def main():
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    for camera in CAMERAS:
        (BUFFER / camera).mkdir(parents=True, exist_ok=True)

    log("Two-camera rolling recorder starting")

    for camera, url in CAMERAS.items():
        start_camera(camera, url)

    try:
        while running:
            now = time.monotonic()

            for camera, url in CAMERAS.items():
                state = states[camera]
                proc = state["proc"]

                if proc is None:
                    if now >= state["restart_after"]:
                        start_camera(camera, url)
                    continue

                exit_code = proc.poll()

                if exit_code is not None:
                    log(f"{camera}: FFmpeg exited, code {exit_code}")
                    state["proc"] = None
                    state["restart_after"] = now + RESTART_DELAY
                    continue

                files = segments_for(camera)

                if files:
                    latest = files[-1]

                    try:
                        stat = latest.stat()
                        marker = (
                            latest.name,
                            stat.st_size,
                            stat.st_mtime_ns,
                        )
                    except FileNotFoundError:
                        marker = None

                    if marker is not None and marker != state["last_file"]:
                        state["last_file"] = marker
                        state["last_activity"] = now

                if now - state["last_activity"] > STALL_TIMEOUT:
                    stop_camera(camera, "no segment activity")

            cleanup()
            time.sleep(CHECK_INTERVAL)

    finally:
        for camera in CAMERAS:
            stop_camera(camera, "recorder shutdown")

        log("Rolling recorder stopped")


if __name__ == "__main__":
    main()
