"""Event archive shared by the webhook, the archiver and the viewer.

Each Meraki motion alert is attached to an event folder on the USB drive:

    /mnt/camera-storage/events/YYYY/MM/DD/<event id>/
        event.json
        nv13.mp4
        nm23.mp4
        .segments/<camera>/*.ts   (copies of RAM segments while pending)

The event id is the local time of the first alert, e.g. 20261109-114558.
Clip timers and motion settings come from settings.toml next to this file.
"""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo
import fcntl
import json
import os
import re
import time
import tomllib

STORAGE_MOUNT = Path("/mnt/camera-storage")
ARCHIVE_ROOT = STORAGE_MOUNT / "events"
BUFFER = Path("/run/surveillance-buffer")
TELEGRAM_CONFIG = Path("/home/alik/surveillance/webhook/telegram_config.json")
SETTINGS_FILE = Path(__file__).resolve().parent / "settings.toml"
LOCAL_TZ = ZoneInfo("Europe/Prague")
VIEWER_BASE_URL = "http://raspberry.local:8080"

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

PAD_SECONDS = 3
DUPLICATE_SECONDS = 5
SETTLE_SECONDS = 60
MIN_CONTINUATION_SECONDS = 10
TELEGRAM_CAPTION_LIMIT = 1024
TELEGRAM_ATTEMPTS = 3
TELEGRAM_RETRY_SECONDS = 5

EVENT_ID_RE = re.compile(r"^\d{8}-\d{6}(-\d{1,2})?$")

DEFAULT_SETTINGS = {
    "pre_seconds": 10,
    "post_seconds": 60,
    "max_seconds": 15 * 60,
    "max_parts": 3,
    "motion_mode": "log",
    "ignore_above_percent": 60,
    "cameras": {
        camera: {"changed_percent": 0.5, "pixel_delta": 25, "next_parts": True}
        for camera in CAMERAS
    },
    "retain_days": 90,
    "min_free_gb": 20,
}

_settings = {"mtime": None, "values": DEFAULT_SETTINGS, "error": None}


class StorageNotMounted(RuntimeError):
    pass


def _number(table, key, default, low, high):
    value = table.get(key, default)

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{key} must be a number")

    if not low <= value <= high:
        raise ValueError(f"{key} must be between {low} and {high}")

    return value


def _parse_settings(raw):
    defaults = DEFAULT_SETTINGS
    clip = raw.get("clip", {})
    motion = raw.get("motion", {})
    storage = raw.get("storage", {})
    mode = motion.get("mode", defaults["motion_mode"])

    if mode not in ("off", "log", "on"):
        raise ValueError('motion mode must be "off", "log" or "on"')

    cameras = {}

    for camera in CAMERAS:
        table = motion.get(camera, {})
        base = defaults["cameras"][camera]
        cameras[camera] = {
            "changed_percent": _number(
                table, "changed_percent", base["changed_percent"], 0.01, 100
            ),
            "pixel_delta": _number(table, "pixel_delta", base["pixel_delta"], 1, 255),
            "next_parts": table.get("next_parts", base["next_parts"]),
        }

        if not isinstance(cameras[camera]["next_parts"], bool):
            raise ValueError("next_parts must be true or false")

    return {
        "pre_seconds": _number(clip, "pre_seconds", defaults["pre_seconds"], 0, 120),
        "post_seconds": _number(clip, "post_seconds", defaults["post_seconds"], 5, 600),
        "max_seconds": 60 * _number(
            clip, "max_minutes", defaults["max_seconds"] / 60, 1, 60
        ),
        "max_parts": int(_number(clip, "max_parts", defaults["max_parts"], 1, 20)),
        "motion_mode": mode,
        "ignore_above_percent": _number(
            motion, "ignore_above_percent", defaults["ignore_above_percent"], 1, 100
        ),
        "cameras": cameras,
        "retain_days": _number(storage, "retain_days", defaults["retain_days"], 1, 3650),
        "min_free_gb": _number(storage, "min_free_gb", defaults["min_free_gb"], 5, 200),
    }


def settings():
    """Current settings.toml values, re-read whenever the file changes.

    A broken file keeps the previous values; see settings_error().
    """
    try:
        mtime = SETTINGS_FILE.stat().st_mtime_ns
    except OSError:
        mtime = None

    if mtime != _settings["mtime"]:
        _settings["mtime"] = mtime

        if mtime is None:
            _settings.update(values=DEFAULT_SETTINGS, error=None)
        else:
            try:
                values = _parse_settings(tomllib.loads(SETTINGS_FILE.read_text()))
                _settings.update(values=values, error=None)
            except Exception as error:
                _settings["error"] = f"{type(error).__name__}: {error}"

    return _settings["values"]


def settings_error():
    settings()
    return _settings["error"]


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

    Only the plain dashboard.meraki.com host opens the app (tested on iOS);
    the shard host in Meraki's deviceUrl (nXXX.dashboard.meraki.com) and
    account.meraki.com open the website instead.
    """
    parts = urlsplit(str(device_url or ""))
    host = parts.hostname or ""

    if (
        parts.scheme != "https"
        or not host.endswith(".meraki.com")
        or "/manage/nodes/new_list/" not in parts.path
    ):
        return None

    query = ""

    if occurred_at:
        try:
            start = parse_utc(str(occurred_at)) - timedelta(seconds=MERAKI_LEAD_SECONDS)
            query = f"timestamp={int(start.timestamp() * 1000)}"
        except ValueError:
            pass

    return urlunsplit(("https", "dashboard.meraki.com", parts.path, query, ""))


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
    """Clip window from the alerts, Pi motion (mode "on") and the settings.

    A continuation clip (`clip_start` set) starts exactly where the previous
    clip ended and carries that clip's last motion time in `carry_until`.
    """
    current = settings()
    occurred = [parse_utc(alert["occurred_at"]) for alert in event["alerts"]]
    received = [parse_utc(alert["received_at"]) for alert in event["alerts"]]
    clip_start = parse_utc(event["clip_start"]) if event.get("clip_start") else None

    first = clip_start or min(occurred)
    ends = occurred + ([clip_start] if clip_start else [])

    if event.get("carry_until"):
        ends.append(parse_utc(event["carry_until"]))

    if event.get("motion_until") and current["motion_mode"] == "on":
        ends.append(parse_utc(event["motion_until"]))

    last = max(ends)
    window_start = clip_start or first - timedelta(
        seconds=current["pre_seconds"] + PAD_SECONDS
    )
    wanted_end = last + timedelta(seconds=current["post_seconds"] + PAD_SECONDS)
    window_end = min(wanted_end, window_start + timedelta(seconds=current["max_seconds"]))
    extract_after = window_end + timedelta(seconds=5)

    if received:
        extract_after = max(
            extract_after, max(received) + timedelta(seconds=SETTLE_SECONDS)
        )

    event["first_occurred"] = iso(first)
    event["last_occurred"] = iso(last)
    event["window_start"] = iso(window_start)
    event["window_end"] = iso(window_end)
    event["wanted_end"] = iso(wanted_end)
    event["extract_after"] = iso(extract_after)


def continuing_cameras(event):
    """Cameras of `event` that may record a next part (next_parts = true)."""
    cameras = settings()["cameras"]
    return [camera for camera in triggered_cameras(event) if cameras[camera]["next_parts"]]


def needs_continuation(event):
    """True if the clip hit max_minutes before motion + post_seconds ended,
    max_parts is not reached and a camera of the event allows next parts."""
    if event.get("continues_in") or not event.get("wanted_end"):
        return False

    if event.get("part", 1) >= settings()["max_parts"] or not continuing_cameras(event):
        return False

    cut = parse_utc(event["wanted_end"]) - parse_utc(event["window_end"])
    return cut.total_seconds() > MIN_CONTINUATION_SECONDS


def new_continuation(event):
    """Pending follow-on clip starting where `event` ends. Call under the lock."""
    start = parse_utc(event["window_end"])
    child = {
        "id": new_event_id(start),
        "status": "pending",
        "created_at": iso(utc_now()),
        "alerts": [],
        "clips": {},
        "cameras": continuing_cameras(event),
        "clip_start": iso(start),
        "carry_until": event["last_occurred"],
        "motion_until": event.get("motion_until"),
        "parent": event["id"],
        "root": event.get("root") or event["id"],
        "part": event.get("part", 1) + 1,
    }
    update_window(child)
    save_event(child)
    event["continues_in"] = child["id"]
    return child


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

    current = settings()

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
                before_first <= current["pre_seconds"] + current["post_seconds"]
                and after_last <= current["post_seconds"]
                and span <= current["max_seconds"]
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


def mark_notified(event_id, alert_index, telegram=None):
    """`telegram` = {"kind": "photo"|"text", "message_id", "caption"} for later edits."""
    with archive_lock():
        event = load_event(event_id)
        event["alerts"][alert_index]["notified"] = True

        if telegram:
            event["alerts"][alert_index]["telegram"] = telegram

        save_event(event)


def triggered_cameras(event):
    """Cameras whose own motion alert is part of the event.

    A continuation clip also keeps the cameras of the clip before it.
    Falls back to all cameras if no alert could be mapped to a known camera.
    """
    involved = {alert.get("camera") for alert in event["alerts"]}
    involved.update(event.get("cameras") or [])
    return [camera for camera in CAMERAS if camera in involved] or list(CAMERAS)


def is_timeout(error):
    return isinstance(getattr(error, "reason", error), TimeoutError)


def _telegram_call(method, fields, idempotent=False):
    """Retries network errors; a timed-out send is not retried, because the
    message may have been delivered already (edits are safe to repeat)."""
    config = json.loads(TELEGRAM_CONFIG.read_text())
    url = f"https://api.telegram.org/bot{config['bot_token']}/{method}"
    body = urlencode({"chat_id": config["chat_id"], **fields}).encode()

    for attempt in range(TELEGRAM_ATTEMPTS):
        try:
            with urlopen(Request(url, data=body), timeout=20) as response:
                result = json.loads(response.read())
            break
        except HTTPError:
            raise
        except (URLError, ConnectionError, TimeoutError) as error:
            if attempt + 1 == TELEGRAM_ATTEMPTS or (is_timeout(error) and not idempotent):
                raise

            time.sleep(TELEGRAM_RETRY_SECONDS * (attempt + 1))

    if not result.get("ok"):
        raise RuntimeError("Telegram rejected the message")


def telegram_text(text):
    """Plain-text Telegram message for system warnings."""
    _telegram_call("sendMessage", {"text": text})


def telegram_append(message, lines):
    """Rewrite a motion alert message as its original caption plus `lines` (HTML)."""
    caption = message["caption"]
    kept = list(lines)

    while kept and len(caption + "\n" + "\n".join(kept)) > TELEGRAM_CAPTION_LIMIT:
        kept.pop(0)

    text = caption + ("\n" + "\n".join(kept) if kept else "")

    if message["kind"] == "photo":
        method, field = "editMessageCaption", "caption"
    else:
        method, field = "editMessageText", "text"

    _telegram_call(method, {
        "message_id": message["message_id"], field: text, "parse_mode": "HTML",
    }, idempotent=True)
