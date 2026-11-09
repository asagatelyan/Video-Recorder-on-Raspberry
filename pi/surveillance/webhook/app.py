from flask import Flask, request, jsonify
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.parse import quote, urlencode, urlsplit
from datetime import timedelta
import html
import json
import hmac
import secrets
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "archive"))

import events

app = Flask(__name__)

SECRET = Path(__file__).with_name(".webhook_secret").read_text().strip()

TG_CONFIG = json.loads(
    Path(__file__).with_name("telegram_config.json").read_text()
)

BOT_TOKEN = TG_CONFIG["bot_token"]
CHAT_ID = TG_CONFIG["chat_id"]

MERAKI_KEY_FILE = Path(__file__).with_name(".meraki_api_key")
VIEWER_BASE_URL = "http://PI_IP:8080"
MERAKI_LEAD_SECONDS = 10


def telegram_request(method, fields, photo=None):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"

    boundary = "----PiWebhook" + secrets.token_hex(12)
    body = bytearray()

    for name, value in fields.items():
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        )
        body.extend(str(value).encode())
        body.extend(b"\r\n")

    if photo is not None:
        image_data, content_type = photo

        body.extend(f"--{boundary}\r\n".encode())
        body.extend(
            b'Content-Disposition: form-data; name="photo"; filename="motion.jpg"\r\n'
        )
        body.extend(f"Content-Type: {content_type}\r\n\r\n".encode())
        body.extend(image_data)
        body.extend(b"\r\n")

    body.extend(f"--{boundary}--\r\n".encode())

    req = Request(
        url,
        data=bytes(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}
    )

    with urlopen(req, timeout=30) as response:
        result = json.loads(response.read())

    if not result.get("ok"):
        raise RuntimeError("Telegram rejected the message")


def meraki_video_link(payload):
    """Dashboard link that opens the camera's video at the event time."""
    try:
        occurred = events.parse_utc(str(payload["occurredAt"]))
    except (KeyError, ValueError):
        return None

    start = occurred - timedelta(seconds=MERAKI_LEAD_SECONDS)
    serial = payload.get("deviceSerial")

    if serial and MERAKI_KEY_FILE.exists():
        query = urlencode({"timestamp": events.iso(start)})
        req = Request(
            f"https://api.meraki.com/api/v1/devices/{quote(str(serial))}"
            f"/camera/videoLink?{query}",
            headers={
                "Authorization": f"Bearer {MERAKI_KEY_FILE.read_text().strip()}",
                "Accept": "application/json",
            },
        )

        try:
            with urlopen(req, timeout=8) as response:
                link = json.loads(response.read()).get("url")

            if link:
                return link
        except Exception as error:
            print(f"Meraki videoLink failed: {type(error).__name__}")

    device_url = str(payload.get("deviceUrl") or "")
    parts = urlsplit(device_url)

    if parts.scheme == "https" and (parts.hostname or "").endswith(".meraki.com"):
        separator = "&" if parts.query else "?"
        return f"{device_url}{separator}timestamp={int(start.timestamp() * 1000)}"

    return None


def send_motion_alert(payload, meraki_url=None, event_id=None):
    device = payload.get("deviceName", "Unknown camera")
    occurred = payload.get("occurredAt", "Time unavailable")
    alert_data = payload.get("alertData") or {}
    image_url = alert_data.get("imageUrl")

    try:
        occurred = events.local_text(events.parse_utc(str(occurred)))
    except ValueError:
        pass

    links = []

    if meraki_url:
        links.append(f'<a href="{html.escape(meraki_url)}">Meraki Dashboard</a>')

    if event_id:
        viewer_url = f"{VIEWER_BASE_URL}/e/{event_id}"
        links.append(f'<a href="{html.escape(viewer_url)}">Local video (home)</a>')

    caption = (
        f"Motion detected!\n"
        f"Camera: {html.escape(str(device))}\n"
        f"Time: {html.escape(str(occurred))}"
    )

    if links:
        caption += "\n" + " | ".join(links)

    photo = None

    if image_url:
        try:
            photo = fetch_snapshot(image_url)
        except Exception as error:
            print(f"Snapshot unavailable: {type(error).__name__}")
            caption += "\n(snapshot unavailable)"

    if photo:
        telegram_request(
            "sendPhoto",
            {"chat_id": CHAT_ID, "caption": caption, "parse_mode": "HTML"},
            photo
        )
    else:
        telegram_request(
            "sendMessage",
            {"chat_id": CHAT_ID, "text": caption, "parse_mode": "HTML"}
        )


def fetch_snapshot(image_url):
    parts = urlsplit(image_url)

    if parts.scheme != "https" or not (parts.hostname or "").endswith(".amazonaws.com"):
        raise ValueError("Unexpected snapshot URL")

    req = Request(
        image_url,
        headers={"User-Agent": "RaspberryPi-Meraki-Webhook"}
    )

    with urlopen(req, timeout=20) as response:
        content_type = response.headers.get("Content-Type", "")

        if not content_type.startswith("image/"):
            raise ValueError("Snapshot URL did not return an image")

        image_data = response.read(8 * 1024 * 1024 + 1)

    if len(image_data) > 8 * 1024 * 1024:
        raise ValueError("Snapshot exceeds 8 MB")

    return image_data, content_type


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"}), 200


@app.route("/meraki", methods=["POST"])
def meraki_webhook():
    payload = request.get_json(silent=True)

    if not isinstance(payload, dict):
        return jsonify({"error": "Expected JSON"}), 400

    received_secret = payload.get("sharedSecret", "")

    if not isinstance(received_secret, str) or not hmac.compare_digest(
        received_secret, SECRET
    ):
        return jsonify({"error": "Unauthorized"}), 401

    alert_type = payload.get("alertTypeId")

    if alert_type != "motion_alert":
        print(f"Ignored non-motion alert: {alert_type}")
        return jsonify({"status": "ignored"}), 200

    device = payload.get("deviceName", "Unknown camera")
    registered = None

    try:
        registered = events.register_alert(payload)
        print(
            f"Archive event {registered['event_id']} "
            f"{'duplicate' if registered['duplicate'] else 'registered'}: {device}"
        )
    except Exception as error:
        print(f"Archive registration failed: {type(error).__name__}: {error}")

    if registered and not registered["notify"]:
        return jsonify({"status": "duplicate"}), 200

    meraki_url = meraki_video_link(payload)
    event_id = registered["event_id"] if registered else None

    try:
        send_motion_alert(payload, meraki_url, event_id)
        print(f"Telegram motion notification sent: {device}")
    except Exception as error:
        print(f"Motion notification failed (Telegram): {type(error).__name__}")
        return jsonify({"error": "Notification failed"}), 500

    if registered:
        try:
            events.mark_notified(
                registered["event_id"], registered["alert_index"], meraki_url
            )
        except Exception as error:
            print(f"Archive notify flag failed: {type(error).__name__}")

    return jsonify({"status": "received"}), 200
