"""Event archive shared by the webhook, the archiver and the viewer.

Each Meraki motion alert is attached to an event folder on the USB drive:

    /mnt/camera-storage/events/YYYY/MM/DD/<event id>/
        event.json
        nv13.mp4
        nm23.mp4

The event id is the local time of the first alert, e.g. 20261109-114558.
"""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo
import fcntl
import json
import os
import re

STORAGE_MOUNT = Path("/mnt/camera-storage")
ARCHIVE_ROOT = STORAGE_MOUNT / "events"
BUFFER = Path("/run/surveillance-buffer")
TELEGRAM_CONFIG = Path("/home/alik/surveillance/webhook/telegram_config.json")
LOCAL_TZ = ZoneInfo("Europe/Prague")

CAMERAS = {
    "nv13": "NV13",
    "nm23": "NV-23",
}

CAMERA_BY_MAC = {
    "6c:7d:b7:64:1a:d5": "nv13",
    "6c:ef:bd:d2:b2:4d": "nm23",
}

MERAKI_VISION_URL = (
    "https://vision.meraki.com/n/738027388935353508/video-walls/738027388935341244"
)
MERAKI_LEAD_SECONDS = 10

PRE_SECONDS = 10
POST_SECONDS = 60
PAD_SECONDS = 3
MAX_EVENT_SECONDS = 300
DUPLICATE_SECONDS = 5
SETTLE_SECONDS = 60

EVENT_ID_RE = re.compile(r"^\d{8}-\d{6}(-\d{1,2})?$")


class StorageNotMounted(RuntimeError):
    pass


def utc_now():
    return datetime.now(timezone.utc)


def parse_utc(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))

    if parsed.tzinfo is None:
        raise ValueError("Timestamp has no timezone")

    return parsed.astimezone(timezone.utc)


def iso(moment):
    text = moment.astimezone(timezone.utc).isoformat(timespec="milliseconds")
    return text.replace("+00:00", "Z")


def local_text(moment):
    return moment.astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")


def camera_for(payload):
    mac = str(payload.get("deviceMac") or "").lower()

    if mac in CAMERA_BY_MAC:
        return CAMERA_BY_MAC[mac]

    name = str(payload.get("deviceName") or "").lower()

    for known_mac, camera in CAMERA_BY_MAC.items():
        if known_mac in name:
            return camera

    return None


def meraki_app_link(device_url, occurred_at=None):
    """Camera page at the event time; iOS opens it in the Meraki app.

    The app claims */n/*/manage/nodes/new_list/* on nXXX.dashboard.meraki.com
    (apple-app-site-association). nXXX.meraki.com only redirects there, and
    iOS does not follow redirects for app links, so the host is rewritten.
    """
    parts = urlsplit(str(device_url or ""))
    host = parts.hostname or ""

    if (
        parts.scheme != "https"
        or not host.endswith(".meraki.com")
        or "/manage/nodes/new_list/" not in parts.path
    ):
        return None

    if not host.endswith(".dashboard.meraki.com"):
        host = host.split(".")[0] + ".dashboard.meraki.com"

    query = ""

    if occurred_at:
        try:
            start = parse_utc(str(occurred_at)) - timedelta(seconds=MERAKI_LEAD_SECONDS)
            query = f"timestamp={int(start.timestamp() * 1000)}"
        except ValueError:
            pass

    return urlunsplit(("https", host, parts.path, query, ""))


def require_storage():
    if not os.path.ismount(STORAGE_MOUNT):
        raise StorageNotMounted(f"{STORAGE_MOUNT} is not mounted")

    ARCHIVE_ROOT.mkdir(exist_ok=True)


def event_dir(event_id):
    if not EVENT_ID_RE.match(event_id):
        raise ValueError("Invalid event id")

    return ARCHIVE_ROOT / event_id[0:4] / event_id[4:6] / event_id[6:8] / event_id


@contextmanager
def archive_lock():
    require_storage()

    with open(ARCHIVE_ROOT / ".lock", "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def load_event(event_id):
    path = event_dir(event_id) / "event.json"
    return json.loads(path.read_text())


def save_event(event):
    folder = event_dir(event["id"])
    folder.mkdir(parents=True, exist_ok=True)
    event["updated_at"] = iso(utc_now())

    tmp = folder / ".event.json.tmp"
    tmp.write_text(json.dumps(event, indent=2))
    os.replace(tmp, folder / "event.json")


def day_dirs(newest_first=True):
    if not ARCHIVE_ROOT.is_dir():
        return []

    days = sorted(ARCHIVE_ROOT.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/[0-9][0-9]"))
    return list(reversed(days)) if newest_first else days


def events_in_day(day):
    for folder in sorted(day.iterdir(), reverse=True):
        if not EVENT_ID_RE.match(folder.name):
            continue

        try:
            yield json.loads((folder / "event.json").read_text())
        except (OSError, ValueError):
            continue


def recent_events(around, days=1):
    """Events whose folder date is within `days` of `around` (local dates)."""
    wanted = {
        (around.astimezone(LOCAL_TZ) - timedelta(days=offset)).strftime("%Y/%m/%d")
        for offset in range(-1, days + 1)
    }

    for day in day_dirs():
        if "/".join(day.parts[-3:]) in wanted:
            yield from events_in_day(day)


def update_window(event):
    occurred = [parse_utc(alert["occurred_at"]) for alert in event["alerts"]]
    received = [parse_utc(alert["received_at"]) for alert in event["alerts"]]

    first, last = min(occurred), max(occurred)
    window_start = first - timedelta(seconds=PRE_SECONDS + PAD_SECONDS)
    window_end = last + timedelta(seconds=POST_SECONDS + PAD_SECONDS)
    extract_after = max(
        window_end + timedelta(seconds=5),
        max(received) + timedelta(seconds=SETTLE_SECONDS),
    )

    event["first_occurred"] = iso(first)
    event["last_occurred"] = iso(last)
    event["window_start"] = iso(window_start)
    event["window_end"] = iso(window_end)
    event["extract_after"] = iso(extract_after)


def new_event_id(first_occurred):
    base = first_occurred.astimezone(LOCAL_TZ).strftime("%Y%m%d-%H%M%S")
    candidate = base
    suffix = 1

    while event_dir(candidate).exists():
        candidate = f"{base}-{suffix}"
        suffix += 1

    return candidate


def register_alert(payload, received_at=None):
    """Attach a Meraki motion alert to an event.

    Returns a dict with the event id, the alert's index in that event,
    whether it is a duplicate delivery, and whether Telegram should be sent.
    """
    occurred = parse_utc(str(payload["occurredAt"]))
    received = received_at or utc_now()
    camera = camera_for(payload)
    alert_id = str(payload.get("alertId") or "")

    alert = {
        "alert_id": alert_id,
        "camera": camera,
        "device_name": payload.get("deviceName"),
        "device_serial": payload.get("deviceSerial"),
        "device_url": payload.get("deviceUrl"),
        "alert_data_keys": sorted((payload.get("alertData") or {}).keys()),
        "occurred_at": iso(occurred),
        "received_at": iso(received),
        "notified": False,
        "duplicates": 0,
    }

    with archive_lock():
        candidates = list(recent_events(occurred))

        for event in candidates:
            for index, existing in enumerate(event["alerts"]):
                same_id = alert_id and existing.get("alert_id") == alert_id
                close = abs(
                    (parse_utc(existing["occurred_at"]) - occurred).total_seconds()
                ) <= DUPLICATE_SECONDS

                if same_id or (existing.get("camera") == camera and close):
                    existing["duplicates"] = existing.get("duplicates", 0) + 1
                    save_event(event)
                    return {
                        "event_id": event["id"],
                        "alert_index": index,
                        "duplicate": True,
                        "notify": not existing.get("notified"),
                    }

        for event in candidates:
            if event["status"] != "pending":
                continue

            first = parse_utc(event["first_occurred"])
            last = parse_utc(event["last_occurred"])
            before_first = (first - occurred).total_seconds()
            after_last = (occurred - last).total_seconds()
            span = (max(last, occurred) - min(first, occurred)).total_seconds()

            if (
                before_first <= PRE_SECONDS + POST_SECONDS
                and after_last <= POST_SECONDS
                and span <= MAX_EVENT_SECONDS
            ):
                event["alerts"].append(alert)
                update_window(event)
                save_event(event)
                return {
                    "event_id": event["id"],
                    "alert_index": len(event["alerts"]) - 1,
                    "duplicate": False,
                    "notify": True,
                }

        event = {
            "id": new_event_id(occurred),
            "status": "pending",
            "created_at": iso(received),
            "alerts": [alert],
            "clips": {},
        }
        update_window(event)
        save_event(event)

        return {
            "event_id": event["id"],
            "alert_index": 0,
            "duplicate": False,
            "notify": True,
        }


def mark_notified(event_id, alert_index):
    with archive_lock():
        event = load_event(event_id)
        event["alerts"][alert_index]["notified"] = True
        save_event(event)


def triggered_cameras(event):
    """Cameras whose own motion alert is part of the event.

    Falls back to all cameras if no alert could be mapped to a known camera.
    """
    involved = {alert.get("camera") for alert in event["alerts"]}
    return [camera for camera in CAMERAS if camera in involved] or list(CAMERAS)


def telegram_text(text):
    """Plain-text Telegram message for system warnings."""
    config = json.loads(TELEGRAM_CONFIG.read_text())
    url = f"https://api.telegram.org/bot{config['bot_token']}/sendMessage"
    body = urlencode({"chat_id": config["chat_id"], "text": text}).encode()

    with urlopen(Request(url, data=body), timeout=20) as response:
        result = json.loads(response.read())

    if not result.get("ok"):
        raise RuntimeError("Telegram rejected the message")
