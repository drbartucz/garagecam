"""Web server, reached from outside only through the Cloudflare Tunnel.

Behind Cloudflare Access (login required):
  /                live view, status and buttons
  /stream.mjpg     live MJPEG stream
  /api/status      status as JSON
  /files/...       saved clips and snapshots
  POST /ack, /siren-on, /siren-off, /siren-test, /test-text, /daily-check

Open to the internet (Cloudflare Access bypass), each checked another way:
  /m/<path>        pictures and clips for texts and emails; HMAC-signed links that expire
  /twilio/ack      Twilio call keypress; Twilio request signature checked
  /twilio/sms      reply SIREN, OFF or OK; Twilio signature and sender number checked
"""

from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

from flask import Flask, Response, abort, jsonify, redirect, render_template_string, request, send_from_directory

from .notify import verify_media

log = logging.getLogger(__name__)

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Garage cam</title>
<style>
 body{font-family:system-ui,sans-serif;margin:0;background:#111;color:#eee}
 main{max-width:960px;margin:auto;padding:12px}
 img.live{width:100%;border-radius:6px;background:#000}
 .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:8px;margin:12px 0}
 .card{background:#222;border-radius:6px;padding:10px} .card b{display:block;font-size:1.4em}
 .alarm{background:#b00020;padding:12px;border-radius:6px;font-weight:bold}
 .problem{background:#6b4b00;padding:12px;border-radius:6px;margin:12px 0} .problem ul{margin:6px 0}
 button{font-size:1em;padding:10px 14px;margin:4px 4px 4px 0;border:0;border-radius:6px;cursor:pointer}
 .ack{background:#ffcc00} .siren{background:#d32f2f;color:#fff} .sirenbar{background:#5a0010;padding:12px;border-radius:6px;margin:12px 0} a{color:#8cf} details{margin-top:12px}
</style></head><body><main>
<h1>Garage cam</h1>
{% if s.alarm.active %}<div class="alarm">ALARM: {{ s.alarm.message }}
 <form method="post" action="ack"><button class="ack">Acknowledge and silence</button></form></div>{% endif %}
{% set broken = s.health|rejectattr("ok")|list %}
{% if broken %}<div class="problem"><b>Not working:</b><ul>
 {% for p in broken %}<li>{{ p.label }} since {{ p.since_text }}: {{ p.reason }}</li>{% endfor %}
 </ul>Retried every minute. Motion uses: {{ s.motion_source }}.</div>{% endif %}
<img class="live" src="stream.mjpg" alt="Live garage camera">
{% if siren_enabled %}<div class="sirenbar">
 {% if s.alarm.siren_state == "uncertain" %}<b>Siren relay did not take OFF: the siren may still be sounding. Retrying every few seconds; check the garage.</b>
  <form method="post" action="siren-off" style="display:inline"><button class="ack">Stop siren</button></form>
 {% elif s.alarm.siren_on %}<b>Siren is sounding.</b>
  <form method="post" action="siren-off" style="display:inline"><button class="ack">Stop siren</button></form>
 {% else %}<form method="post" action="siren-on" onsubmit="return confirm('Sound the garage siren now?')">
  <button class="siren">Sound siren</button> stops by itself after {{ siren_minutes }} min</form>
 {% endif %}</div>{% endif %}
<div class="grid">
 <div class="card">Temperature<b>{{ s.temp_f if s.temp_f is not none else "--" }}°F</b>alarm at {{ s.high_temp_f|int }}°F</div>
 <div class="card">Rising<b>{{ s.rate_f_per_min }}°F/min</b>alarm at {{ s.rise_rate_f_per_min|int }}</div>
 <div class="card">24 h range<b>{{ s.low_24h }}–{{ s.high_24h }}°F</b></div>
 <div class="card">Humidity<b>{{ s.humidity if s.humidity is not none else "--" }}%</b></div>
 <div class="card">Motion 24 h<b>{{ s.motion_events_24h }}</b>{{ "moving now" if s.motion_active else "" }}</div>
 <div class="card">Disk free<b>{{ s.disk_free_gb }} GB</b>of {{ s.disk_total_gb }} GB</div>
 <div class="card">WiFi<b>{{ s.wifi_dbm if s.wifi_dbm is not none else "--" }} dBm</b></div>
 <div class="card">Pi CPU<b>{{ s.cpu_temp_c|round|int if s.cpu_temp_c is not none else "--" }}°C</b>up {{ s.uptime }}</div>
</div>
<form method="post" action="siren-test" style="display:inline"><button>Test siren (3 s)</button></form>
<form method="post" action="test-text" style="display:inline"><button>Send test text</button></form>
<form method="post" action="daily-check" style="display:inline"><button>Send daily check now</button></form>
{% if simulate %}<form method="post" action="sim-motion" style="display:inline"><button>Simulate motion</button></form>{% endif %}
<details><summary>Parts</summary><ul>
{% for p in s.health %}<li>{{ p.label }}: {{ "working" if p.ok else "NOT WORKING (" ~ p.reason ~ ")" }}</li>{% endfor %}
</ul></details>
<details open><summary>Motion clips (kept {{ days }} days)</summary>
{% for day, files in clips.items() %}<h3>{{ day }}</h3>
 {% for f in files %}<a href="files/clips/{{ day }}/{{ f }}">{{ f[:2] }}:{{ f[2:4] }}:{{ f[4:6] }}{% if "_first" in f %} (first {{ first_sec }} s){% elif "_rest" in f %} (rest){% endif %}</a> {% endfor %}
{% else %}<p>No clips yet.</p>{% endfor %}
</details>
</main></body></html>"""


def twiml(text: str) -> Response:
    return Response(f"<Response><Say>{escape(text)}</Say></Response>", mimetype="text/xml")


# Words Twilio's opt-out handling answers on its own; don't send help on top.
TWILIO_KEYWORDS = {"stop", "stopall", "unsubscribe", "cancel", "end", "quit", "start", "unstop",
                   "yes", "help", "info", "revoke", "optout"}


def twiml_message(text: str) -> Response:
    """Reply only to the person who texted."""
    return Response(f"<Response><Message>{escape(text)}</Message></Response>", mimetype="text/xml")


def create_app(gc) -> Flask:
    cfg = gc.cfg
    data_dir = Path(cfg.data_dir).resolve()
    app = Flask(__name__)

    def twilio_ok() -> bool:
        # Twilio signs the public URL it called, not the local one cloudflared forwards to.
        url = cfg.public_base_url + request.full_path.rstrip("?")
        ok = gc.notifier.validate_twilio_request(url, request.form.to_dict(), request.headers.get("X-Twilio-Signature", ""))
        if not ok:
            log.warning("Rejected Twilio request with bad signature from %s", request.headers.get("Cf-Connecting-Ip"))
        return ok

    def who() -> str:
        return request.headers.get("Cf-Access-Authenticated-User-Email") or "the web page"

    @app.before_request
    def same_site_posts_only():
        # Access login cookies ride along on cross-site requests, so a page elsewhere could
        # otherwise press these buttons for you. Browsers send Origin on every POST.
        if request.method == "POST" and not request.path.startswith("/twilio/"):
            origin = request.headers.get("Origin")
            if origin and urlsplit(origin).netloc not in (request.host, urlsplit(cfg.public_base_url).netloc):
                log.warning("Rejected cross-site POST to %s from %s", request.path, origin)
                abort(403)

    @app.get("/")
    def index():
        return render_template_string(PAGE, s=gc.status(), clips=gc.storage.list_clips(), first_sec=f"{gc.cfg.first_clip_sec:g}",
                                      days=cfg.retention_days, simulate=cfg.simulate,
                                      siren_enabled=cfg.siren_enabled, siren_minutes=f"{cfg.siren_max_sec / 60:g}")

    @app.get("/api/status")
    def api_status():
        return jsonify(gc.status())

    @app.get("/stream.mjpg")
    def stream():
        def frames():
            while True:
                frame = gc.camera.stream.wait_frame()
                if frame:
                    yield b"--FRAME\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(frame) + frame + b"\r\n"

        return Response(frames(), mimetype="multipart/x-mixed-replace; boundary=FRAME",
                        headers={"Cache-Control": "no-store"})

    @app.get("/files/<path:rel>")
    def files(rel):
        return send_from_directory(data_dir, rel)

    @app.post("/ack")
    def ack():
        gc.alarm.acknowledge(who())
        return redirect("./")

    @app.post("/siren-on")
    def siren_on():
        gc.alarm.sound_siren(who())
        return redirect("./")

    @app.post("/siren-off")
    def siren_off():
        gc.alarm.silence(who())
        return redirect("./")

    @app.post("/siren-test")
    def siren_test():
        if gc.alarm.active or gc.siren.is_on:
            return "The siren is already sounding (or an alarm is active), so no test now.", 409
        gc.siren.test(3)
        return redirect("./")

    @app.post("/test-text")
    def test_text():
        gc.notifier.text("Garage cam test text.", gc.snapshot("test"))
        return redirect("./")

    @app.post("/daily-check")
    def daily_check():
        queued = gc.send_daily_check()
        if request.accept_mimetypes.best == "application/json":  # python -m garagecam --daily-check
            numbers = gc.cfg.alert_numbers
            return jsonify(queued=queued, failed=[n for n in numbers if n not in queued])
        return redirect("./")

    @app.post("/sim-motion")
    def sim_motion():
        if not cfg.simulate:
            abort(404)
        import time
        gc.camera.force_motion_until = time.time() + 5
        if gc.pir:
            gc.pir.last_motion = time.time() + 5
        return redirect("./")

    # ---------------------------------------------------------- public routes

    @app.get("/m/<path:rel>")
    def media(rel):
        if not rel.startswith(("snapshots/", "clips/")) or not verify_media(
            cfg.media_signing_secret, rel, request.args.get("e"), request.args.get("s")
        ):
            abort(404)
        return send_from_directory(data_dir, rel)

    @app.post("/twilio/ack")
    def twilio_ack():
        if not twilio_ok():
            abort(403)
        if request.form.get("Digits") == "1":
            if gc.alarm.acknowledge(request.form.get("To", "phone"), request.args.get("alarm")):
                if gc.alarm.last.siren_off_ok is False:  # same OFF result as the texts and web page
                    return twiml("Alarm acknowledged and calls have stopped. But the siren relay did not "
                                 "take the off command, so the siren may still be sounding. "
                                 "It keeps retrying. Check the garage. Goodbye.")
                return twiml("Alarm acknowledged. The siren is off and calls have stopped. Goodbye.")
            return twiml("This alarm was already acknowledged. Goodbye.")
        return twiml("Not acknowledged. You will be called again.")

    @app.post("/twilio/sms")
    def twilio_sms():
        if not twilio_ok():
            abort(403)
        sender = request.form.get("From", "")
        word = (request.form.get("Body", "").strip().lower().split() or [""])[0].strip(".!")
        if sender not in cfg.alert_numbers:
            return Response("<Response/>", mimetype="text/xml")
        # Not "STOP": Twilio treats that as an opt-out from all texts.
        if word == "siren":
            if not gc.siren.enabled:
                return twiml_message("The siren is turned off in settings (SIREN_ENABLED).")
            if not gc.siren.working:
                return twiml_message("The siren relay is not working right now, so the siren can't sound.")
            gc.alarm.sound_siren(sender)
        elif word in ("off", "ok", "ack", "silence", "quiet"):
            if gc.alarm.silence(sender) is None:
                return twiml_message("Nothing is sounding. Reply SIREN to sound the siren.")
        elif word in TWILIO_KEYWORDS:
            pass  # Twilio answers these itself
        else:
            return twiml_message("Reply SIREN to sound the garage siren, or OFF to stop it "
                                 "(OK also acknowledges an alarm).")
        return Response("<Response/>", mimetype="text/xml")

    return app
