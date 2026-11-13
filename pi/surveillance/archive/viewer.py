"""LAN-only web page for watching archived event clips.

Served on port 8080. It is not reachable through ngrok, which only
forwards the webhook port. Every page requires a form login against the
hashed credentials in .viewer_auth.json (created with set_viewer_password.py).
HTTP Basic auth is not used: managed Chrome blocks it on plain HTTP.
"""

from datetime import timedelta
from pathlib import Path
import hashlib
import hmac
import json
import os
import secrets
import time
from urllib.parse import quote

from flask import (
    Flask, abort, redirect, render_template_string, request, send_file, session,
)
from flask.sessions import SecureCookieSessionInterface
from werkzeug.security import check_password_hash

import events
from events import CAMERAS, local_text, parse_utc, utc_now

LIST_DAYS = 14
LIST_LIMIT = 300

HERE = Path(__file__).resolve().parent
AUTH_FILE = HERE / ".viewer_auth.json"
SESSION_KEY_FILE = HERE / ".viewer_session_key"
FAILED_LOGIN_DELAY = 1.0
SESSION_DAYS = 30


class Sha256SessionInterface(SecureCookieSessionInterface):
    digest_method = staticmethod(hashlib.sha256)


def session_key():
    try:
        return SESSION_KEY_FILE.read_text().strip()
    except FileNotFoundError:
        key = secrets.token_hex(32)
        fd = os.open(SESSION_KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)

        with os.fdopen(fd, "w") as handle:
            handle.write(key)

        return key


app = Flask(__name__)
app.session_interface = Sha256SessionInterface()
app.config.update(
    SECRET_KEY=session_key(),
    SESSION_COOKIE_NAME="viewer",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(days=SESSION_DAYS),
)


def load_credentials():
    try:
        return json.loads(AUTH_FILE.read_text())
    except (OSError, ValueError):
        return None


def credentials_version(credentials):
    """Changes whenever the password is changed, which ends old sessions."""
    return hashlib.sha256(credentials["hash"].encode()).hexdigest()[:16]


def logged_in():
    credentials = load_credentials()

    return bool(
        credentials
        and session.get("user") == credentials.get("user")
        and session.get("version") == credentials_version(credentials)
    )


def safe_next(target):
    if target and target.startswith("/") and not target.startswith("//"):
        return target

    return "/"


LOGIN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Login - Motion events</title>
<style>
  body { font-family: -apple-system, system-ui, sans-serif; background: #111; color: #eee;
         display: flex; justify-content: center; padding-top: 12vh; margin: 0; }
  form { background: #1d1d1d; padding: 24px; border-radius: 10px; width: 280px; }
  input { width: 100%; box-sizing: border-box; padding: 10px; margin: 6px 0 14px;
          border-radius: 6px; border: 1px solid #444; background: #111; color: #eee; }
  button { width: 100%; padding: 10px; border: 0; border-radius: 6px;
           background: #8ab4f8; color: #111; font-weight: 600; }
  .notice { border: 1px solid #c62828; background: #3b1111; color: #ffcdd2;
            padding: 8px 12px; margin-bottom: 12px; border-radius: 6px; }
</style></head><body>
<form method="post" action="/login">
  <h2>Motion events</h2>
  {% if error %}<div class="notice">{{ error }}</div>{% endif %}
  <label>User<input name="user" autocomplete="username" autocapitalize="none" required></label>
  <label>Password<input name="password" type="password" autocomplete="current-password" required></label>
  <input type="hidden" name="next" value="{{ next }}">
  <button type="submit">Log in</button>
</form></body></html>
"""


@app.before_request
def require_login():
    if request.endpoint in ("login", "login_submit") or logged_in():
        return None

    if request.path.endswith(".mp4"):
        abort(401)

    return redirect(f"/login?next={quote(request.full_path.rstrip('?'), safe='/')}")


@app.get("/login")
def login():
    return render_template_string(
        LOGIN_PAGE, error=None, next=safe_next(request.args.get("next"))
    )


@app.post("/login")
def login_submit():
    credentials = load_credentials()
    user = request.form.get("user", "").strip()
    password = request.form.get("password", "")
    target = safe_next(request.form.get("next"))

    valid = bool(credentials) and hmac.compare_digest(
        user, str(credentials.get("user", ""))
    ) and check_password_hash(credentials.get("hash", ""), password)

    if not valid:
        time.sleep(FAILED_LOGIN_DELAY)
        return render_template_string(
            LOGIN_PAGE, error="Wrong user or password.", next=target
        ), 401

    session.clear()
    session.permanent = True
    session["user"] = user
    session["version"] = credentials_version(credentials)
    return redirect(target)


@app.post("/logout")
def logout():
    session.clear()
    return redirect("/login")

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
<header><a href="/">Motion events</a>
  <form method="post" action="/logout" style="float:right;margin:0">
    <button type="submit" style="background:none;border:0;color:#8ab4f8;font:inherit;cursor:pointer">Log out</button>
  </form>
</header>
<main>
{% if event %}
  <h1>{{ local_time }}</h1>
  <div class="meta">
    Triggered by: {{ triggers }}<br>
    Status: <span class="s-{{ event.status }}">{{ event.status }}</span>
    {% if motion_until %}<br>Pi saw motion until {{ motion_until }}{% endif %}
    {% if event.parent or event.continues_in %}<br>Clip part {{ event.part or 1 }}
      {% if event.parent %}&middot; <a href="/e/{{ event.parent }}">previous clip</a>{% endif %}
      {% if event.continues_in %}&middot; <a href="/e/{{ event.continues_in }}">next clip</a>{% endif %}
    {% endif %}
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
        <td>{{ row.length }}</td>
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

    if event.get("parent"):
        names.insert(0, "motion continued")

    return ", ".join(names)


def length_for(event):
    seconds = max(
        (clip.get("seconds") or 0 for clip in event.get("clips", {}).values()), default=0
    )

    if not seconds:
        return ""

    seconds = int(round(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


def app_links_for(event):
    """Meraki app link per camera, at this clip's start time."""
    alerts = list(event["alerts"])

    if event.get("root"):
        try:
            alerts += events.load_event(event["root"])["alerts"]
        except (ValueError, OSError):
            pass

    links = {}

    for alert in alerts:
        camera = alert.get("camera")
        moment = alert["occurred_at"] if not event.get("clip_start") else event["clip_start"]
        link = events.meraki_app_link(alert.get("device_url"), moment)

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
                "length": length_for(event),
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
        motion_until=local_text(parse_utc(event["motion_until"]))
        if event.get("motion_until") else None,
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
