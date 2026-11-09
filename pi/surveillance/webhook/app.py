from flask import Flask, request, jsonify
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.parse import urlsplit
from datetime import datetime, timezone
import json
import hmac
import secrets

app = Flask(__name__)

SECRET = Path(__file__).with_name(".webhook_secret").read_text().strip()

TG_CONFIG = json.loads(
    Path(__file__).with_name("telegram_config.json").read_text()
)

BOT_TOKEN = TG_CONFIG["bot_token"]
CHAT_ID = TG_CONFIG["chat_id"]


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


def send_motion_alert(payload):
    device = payload.get("deviceName", "Unknown camera")
    occurred = payload.get("occurredAt", "Time unavailable")
    alert_data = payload.get("alertData") or {}
    image_url = alert_data.get("imageUrl")

    caption = (
        f"Motion detected!\n"
        f"Camera: {device}\n"
        f"Time: {occurred}"
    )

    if image_url:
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

        telegram_request(
            "sendPhoto",
            {"chat_id": CHAT_ID, "caption": caption},
            (image_data, content_type)
        )
    else:
        telegram_request(
            "sendMessage",
            {"chat_id": CHAT_ID, "text": caption}
        )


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

    try:
        send_motion_alert(payload)
        print(
            f"Telegram motion notification sent: "
            f"{payload.get('deviceName', 'Unknown camera')}"
        )
        return jsonify({"status": "received"}), 200

    except Exception as error:
        print(f"Motion notification failed: {type(error).__name__}")
        return jsonify({"error": "Notification failed"}), 500
