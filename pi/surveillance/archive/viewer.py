"""LAN-only web page for watching archived event clips.

Served on port 8080. It is not reachable through ngrok, which only
forwards the webhook port. Every request requires HTTP Basic login
against the hashed credentials in .viewer_auth.json
(created with set_viewer_password.py).
"""

from datetime import timedelta
from pathlib import Path
import hashlib
import hmac
import json
import time

from flask import Flask, Response, abort, render_template_string, request, send_file
from werkzeug.security import check_password_hash

import events
from events import CAMERAS, local_text, parse_utc, utc_now

app = Flask(__name__)

LIST_DAYS = 14
LIST_LIMIT = 300

AUTH_FILE = Path(__file__).with_name(".viewer_auth.json")
FAILED_LOGIN_DELAY = 1.0

_verified = {"mtime": None, "digests": set()}


def _login_ok():
    auth = request.authorization

    if not auth or auth.type != "basic":
        return False

    try:
        mtime = AUTH_FILE.stat().st_mtime_ns
        credentials = json.loads(AUTH_FILE.read_text())
    except (OSError, ValueError):
        return False

    if _verified["mtime"] != mtime:
        _verified["mtime"] = mtime
        _verified["digests"] = set()

    # Video players send many range requests; avoid re-running scrypt for each.
    digest = hashlib.sha256(
        f"{auth.username}\0{auth.password}".encode()
    ).hexdigest()

    if digest in _verified["digests"]:
        return True

    valid = hmac.compare_digest(
        str(auth.username or ""), str(credentials.get("user", ""))
    ) and check_password_hash(credentials.get("hash", ""), auth.password or "")

    if valid:
        _verified["digests"].add(digest)

    return valid


@app.before_request
def require_login():
    if _login_ok():
        return None

    if request.authorization:
        time.sleep(FAILED_LOGIN_DELAY)

    return Response(
        "Login required",
        401,
        {"WWW-Authenticate": 'Basic realm="Motion events", charset="UTF-8"'},
    )

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{% if refresh %}<meta http-equiv="refresh" content="15">{% endif %}
<title>{{ title }}</title>
<style>
  body { font-family: -apple-system, system-ui, sans-serif; margin: 0;
         background: #111; color: #eee; }
  header { padding: 12px 16px; background: #1d1d1d; }
  header a { color: #8ab4f8; text-decoration: none; }
  main { padding: 12px 16px; }
  a { color: #8ab4f8; }
  video { width: 100%; max-width: 1280px; background: #000; display: block; }
  h2 { margin: 18px 0 6px; font-size: 1.05em; }
  .meta { color: #aaa; font-size: 0.9em; }
  .notice { border: 1px solid #c62828; background: #3b1111; color: #ffcdd2;
            padding: 8px 12px; margin: 10px 0; border-radius: 6px; }
  table { border-collapse: collapse; width: 100%; max-width: 900px; }
  td, th { text-align: left; padding: 6px 8px; border-bottom: 1px solid #333; }
  .s-done { color: #81c784; } .s-pending, .s-extracting { color: #ffd54f; }
  .s-partial, .s-failed { color: #e57373; }
</style>
</head>
<body>
<header><a href="/">Motion events</a></header>
<main>
{% if event %}
  <h1>{{ local_time }}</h1>
  <div class="meta">
    Triggered by: {{ triggers }}<br>
    Status: <span class="s-{{ event.status }}">{{ event.status }}</span>
  </div>
  {% if event.status in ("pending", "extracting") %}
    <div class="notice">Video is still being saved. This page refreshes automatically.</div>
  {% endif %}
  {% for camera in cameras %}
    {% set clip = event.clips.get(camera) %}
    <h2>{{ names[camera] }}
      {% if app_links.get(camera) %}&middot; <a href="{{ app_links[camera] }}">Open in Meraki app</a>{% endif %}
    </h2>
    {% if clip and clip.file %}
      <video controls playsinline preload="metadata"
             src="/e/{{ event.id }}/{{ camera }}.mp4"></video>
      <div class="meta">{{ clip.seconds }} s, {{ "%.1f"|format(clip.bytes / 1e6) }} MB
        &middot; <a href="/e/{{ event.id }}/{{ camera }}.mp4" download>download</a></div>
    {% endif %}
    {% if clip and clip.issues %}
      <div class="notice">{{ clip.status }}: {{ clip.issues|join("; ") }}</div>
    {% endif %}
  {% endfor %}
{% else %}
  <h1>Motion events (last {{ days }} days)</h1>
  {% if not rows %}<p>No events yet.</p>{% endif %}
  <table>
    {% for row in rows %}
      <tr>
        <td><a href="/e/{{ row.id }}">{{ row.time }}</a></td>
        <td>{{ row.triggers }}</td>
        <td class="s-{{ row.status }}">{{ row.status }}</td>
      </tr>
    {% endfor %}
  </table>
{% endif %}
</main>
</body>
</html>
"""


def triggers_for(event):
    names = []

    for alert in event["alerts"]:
        name = CAMERAS.get(alert.get("camera")) or alert.get("device_name") or "?"

        if name not in names:
            names.append(name)

    return ", ".join(names)


def app_links_for(event):
    links = {}

    for alert in event["alerts"]:
        camera = alert.get("camera")
        link = events.meraki_app_link(alert.get("device_url"), alert["occurred_at"])

        if camera and link and camera not in links:
            links[camera] = link

    return links


@app.get("/")
def index():
    cutoff = utc_now() - timedelta(days=LIST_DAYS)
    rows = []

    for day in events.day_dirs():
        for event in events.events_in_day(day):
            first = parse_utc(event["first_occurred"])

            if first < cutoff:
                continue

            rows.append({
                "id": event["id"],
                "time": local_text(first),
                "triggers": triggers_for(event),
                "status": event["status"],
            })

        if len(rows) >= LIST_LIMIT:
            break

    return render_template_string(
        PAGE, title="Motion events", rows=rows[:LIST_LIMIT],
        days=LIST_DAYS, event=None, refresh=False,
    )


@app.get("/e/<event_id>")
def event_page(event_id):
    try:
        event = events.load_event(event_id)
    except (ValueError, OSError):
        abort(404)

    return render_template_string(
        PAGE,
        title=f"Event {event_id}",
        event=event,
        names=CAMERAS,
        cameras=[c for c in CAMERAS if c in event["clips"]]
        or events.triggered_cameras(event),
        app_links=app_links_for(event),
        local_time=local_text(parse_utc(event["first_occurred"])),
        triggers=triggers_for(event),
        refresh=event["status"] in ("pending", "extracting"),
    )


@app.get("/e/<event_id>/<camera>.mp4")
def event_clip(event_id, camera):
    if camera not in CAMERAS:
        abort(404)

    try:
        path = events.event_dir(event_id) / f"{camera}.mp4"
    except ValueError:
        abort(404)

    if not path.is_file():
        abort(404)

    return send_file(path, mimetype="video/mp4", conditional=True)
