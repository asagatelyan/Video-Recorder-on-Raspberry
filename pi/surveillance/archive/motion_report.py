#!/usr/bin/env python3
"""Telegram summary of the motion log and recordings of the last 24 hours.

Shows per camera the motion score of the empty scene (outside recordings)
for day and night, how often it crosses the current changed_percent, and a
suggested threshold. Changes no settings.
    python3 motion_report.py            send to Telegram
    python3 motion_report.py --print    print only
"""

from datetime import datetime, timedelta
import csv
import shutil
import sys

import events
from events import BUFFER, CAMERAS, LOCAL_TZ, STORAGE_MOUNT, parse_utc, utc_now

MOTION_LOG = STORAGE_MOUNT / "motion-log"
HOURS = 24
DAY_HOURS = range(8, 16)
NIGHT_HOURS = set(range(18, 24)) | set(range(0, 7))
CANDIDATES = [0.2, 0.3, 0.5, 0.75, 1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10, 15]
TARGET_HITS_PER_HOUR = 2
SEGMENT_SECONDS = {"nv13": 2.93, "nm23": 4.0}


def percentile(values, share):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(share * len(ordered)))]


def load_scores(start):
    rows = []

    for offset in (1, 0):
        day = (utc_now() - timedelta(days=offset)).astimezone(LOCAL_TZ)
        path = MOTION_LOG / f"{day:%Y-%m-%d}.csv"

        if not path.exists():
            continue

        with open(path) as handle:
            for row in csv.DictReader(handle):
                moment = datetime.strptime(row["local_time"], "%Y-%m-%d %H:%M:%S").replace(
                    tzinfo=LOCAL_TZ
                )

                if moment >= start:
                    rows.append((moment, row["camera"], float(row["changed_percent"])))

    return rows


def period_summary(scores, threshold, segment_seconds):
    if len(scores) < 30:
        return "not enough data"

    hours = len(scores) * segment_seconds / 3600
    hits = sum(score >= threshold for score in scores) / hours
    suggested = next(
        (value for value in CANDIDATES
         if sum(score >= value for score in scores) / hours <= TARGET_HITS_PER_HOUR),
        None,
    )
    return (
        f"median {percentile(scores, 0.5):.2f}, p95 {percentile(scores, 0.95):.2f}, "
        f"max {max(scores):.2f}; hits {hits:.1f}/h; "
        f"suggested {suggested if suggested is not None else '>15'}"
    )


def build_report():
    now = utc_now()
    start = now - timedelta(hours=HOURS)
    current = events.settings()
    recordings = [
        event for event in events.recent_events(now, days=2)
        if parse_utc(event["first_occurred"]) >= start
    ]
    windows = [
        (parse_utc(event["window_start"]), parse_utc(event["window_end"]))
        for event in recordings
    ]
    scores = load_scores(start.astimezone(LOCAL_TZ))
    lines = [
        f"Motion report {start.astimezone(LOCAL_TZ):%d.%m %H:%M} - "
        f"{now.astimezone(LOCAL_TZ):%d.%m %H:%M}",
        f"Mode: {current['motion_mode']}. Scores outside recordings (mostly empty "
        f"scene, may include real motion that Meraki did not alert on). "
        f"hits = checks at or above the current threshold; suggested = lowest "
        f"threshold with <= {TARGET_HITS_PER_HOUR} hits/hour.",
    ]

    for camera, name in CAMERAS.items():
        threshold = current["cameras"][camera]["changed_percent"]
        idle = [
            (moment, score) for moment, cam, score in scores
            if cam == camera and not any(a <= moment <= b for a, b in windows)
        ]
        day = [score for moment, score in idle if moment.hour in DAY_HOURS]
        night = [score for moment, score in idle if moment.hour in NIGHT_HOURS]
        lines += [
            "",
            f"{name} (now {threshold}%):",
            f" day 08-16: {period_summary(day, threshold, SEGMENT_SECONDS[camera])}",
            f" night 18-07: {period_summary(night, threshold, SEGMENT_SECONDS[camera])}",
        ]

    by_camera = {camera: 0 for camera in CAMERAS}
    lengths, capped, parts, failed = [], 0, 0, 0

    for event in recordings:
        for camera in events.triggered_cameras(event):
            by_camera[camera] += 1

        seconds = max((clip.get("seconds") or 0 for clip in event["clips"].values()), default=0)
        lengths.append(seconds)
        capped += seconds >= current["max_seconds"] - 5
        parts += event.get("part", 1) > 1
        failed += event["status"] in ("failed", "partial")

    lines.append("")

    if recordings:
        lines.append(
            f"Recordings: {len(recordings)} ("
            + ", ".join(f"{CAMERAS[c]} {n}" for c, n in by_camera.items())
            + f"); median {percentile(lengths, 0.5) / 60:.1f} min, longest "
            f"{max(lengths) / 60:.1f} min; at max length {capped}; next parts {parts}; "
            f"failed/partial {failed}"
        )
    else:
        lines.append("Recordings: none")

    usb = shutil.disk_usage(STORAGE_MOUNT)
    ram = shutil.disk_usage(BUFFER)
    lines.append(
        f"USB free {usb.free / 1e9:.0f} GB; RAM buffer {100 * ram.used / ram.total:.0f}%"
    )
    return "\n".join(lines)


def main():
    report = build_report()

    if "--print" in sys.argv:
        print(report)
    else:
        events.telegram_text(report)


if __name__ == "__main__":
    main()
