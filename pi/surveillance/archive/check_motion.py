#!/usr/bin/env python3
"""Tries the motion check on the newest RAM segments of each camera.

Prints decode time and the change between consecutive segments, which helps
choose changed_percent in settings.toml. Changes nothing.
    python3 ~/surveillance/archive/check_motion.py [segments-per-camera]
"""

import sys
import time

import archiver
import events


def main():
    count = int(sys.argv[1]) if len(sys.argv) > 1 else 6
    current = events.settings()
    print(
        f"settings: motion {current['motion_mode']}, before {current['pre_seconds']}s, "
        f"after {current['post_seconds']}s, max {current['max_seconds'] / 60:g} min"
    )
    failed = False

    for camera, name in events.CAMERAS.items():
        segments = archiver.completed_segments(camera)[-count:]

        if len(segments) < 2:
            print(f"{name}: not enough segments in the RAM buffer")
            failed = True
            continue

        frames, took = [], []

        for _, _, path in segments:
            started = time.perf_counter()
            frames.append(archiver.keyframe(path))
            took.append(time.perf_counter() - started)

        sensitivity = current["cameras"][camera]
        scores, compare = [], []

        for before, after in zip(frames, frames[1:]):
            if before and after:
                started = time.perf_counter()
                changed, _ = archiver.frame_change(before, after, sensitivity["pixel_delta"])
                compare.append(time.perf_counter() - started)
                scores.append(f"{changed:.2f}%")

        decoded = sum(1 for frame in frames if frame)
        print(
            f"{name}: decoded {decoded}/{len(frames)} keyframes, "
            f"{1000 * sum(took) / len(took):.0f} ms each, compare "
            f"{1000 * sum(compare) / max(len(compare), 1):.0f} ms; change: {' '.join(scores)} "
            f"(motion at >= {sensitivity['changed_percent']}%)"
        )
        failed = failed or decoded != len(frames)

    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
