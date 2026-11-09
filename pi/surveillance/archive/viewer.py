"""LAN-only web page for watching archived event clips.

Served on port 8080. It is not reachable through ngrok, which only
forwards the webhook port.
"""

from datetime import timedelta

from flask import Flask, abort, render_template_string, send_file

import events
from events import CAMERAS, local_text, parse_utc, utc_now

app = Flask(__name__)

LIST_DAYS = 14
LIST_LIMIT = 300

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
    Status: <span class="s-{{ event.status }}">{{ event.status }}</span><br>
    <a href="{{ vision_url }}">Meraki Vision video wall</a>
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


TEST_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Meraki app link test</title>
<style>body{font-family:-apple-system,system-ui,sans-serif;padding:16px;background:#111;color:#eee}
a{display:block;margin:10px 0;padding:12px;background:#1d1d1d;color:#8ab4f8;border-radius:8px;
text-decoration:none;word-break:break-all}</style></head><body>
<h1>Meraki app link test</h1>
<p>Open this page in Safari, tap each link, and note which one opens the Meraki app.
Time used: {{ time }} (2 minutes ago).</p>
{% for camera, variants in links.items() %}
  <h2>{{ camera }}</h2>
  {% for label, url in variants %}<a href="{{ url }}"><b>{{ label }}</b><br>{{ url }}</a>{% endfor %}
{% endfor %}
</body></html>
"""


@app.get("/meraki-test")
def meraki_test():
    moment = utc_now() - timedelta(minutes=2)
    device_urls = {}

    for day in events.day_dirs():
        for event in events.events_in_day(day):
            for alert in event["alerts"]:
                camera = alert.get("camera")

                if camera and alert.get("device_url") and camera not in device_urls:
                    device_urls[camera] = alert["device_url"]

        if len(device_urls) == len(CAMERAS):
            break

    links = {}

    for camera, device_url in device_urls.items():
        dashboard = events.meraki_app_link(device_url, events.iso(moment))

        if not dashboard:
            continue

        path_and_query = dashboard.split(".meraki.com", 1)[1]
        links[CAMERAS[camera]] = [
            ("1. account.meraki.com", f"https://account.meraki.com{path_and_query}"),
            ("2. dashboard.meraki.com", f"https://dashboard.meraki.com{path_and_query}"),
            ("3. current link (shard host)", dashboard),
        ]

    return render_template_string(TEST_PAGE, links=links, time=local_text(moment))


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
        vision_url=events.MERAKI_VISION_URL,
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
