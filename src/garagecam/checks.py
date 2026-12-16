"""Command line checks: --check-config tries each part once, --test-text sends a
test text only, --test-email sends a test email only.

Neither one needs the whole app, so a missing sensor or a pin held by the running
service shows up as one FAIL line instead of a traceback.
"""

from __future__ import annotations

import logging
import tempfile
import time
from pathlib import Path

from . import backup, netwatch
from .camera import make_camera
from .config import Config
from .gpio import PIR, Siren, SirenPower, SupplyPower
from .health import explain
from .mailer import Mailer
from .notify import Notifier
from .storage import Storage
from .temperature import make_sensor

log = logging.getLogger(__name__)


def _storage(cfg: Config) -> str:
    Storage(cfg.data_dir, cfg.retention_days, cfg.min_free_gb)
    probe = Path(cfg.data_dir) / ".write-test"
    probe.write_text("ok")
    probe.unlink()
    return f"{cfg.data_dir} is writable"


def _temp(cfg: Config) -> str:
    sensor = make_sensor(cfg.temp_sensor, cfg.temp_i2c_address, cfg.data_dir)
    r = sensor.read()
    hum = f", humidity {r.humidity:.0f}%" if r.humidity is not None else ""
    return f"{cfg.temp_sensor}: {r.temp_f:.1f}°F{hum}"


def _camera(cfg: Config) -> str:
    cam = make_camera(cfg)
    try:
        cam.start()
        time.sleep(1)
        with tempfile.TemporaryDirectory() as tmp:
            cam.snapshot(Path(tmp) / "check.jpg")
    finally:
        cam.close()
    return "took a picture"


def _pir(cfg: Config) -> str:
    pir = PIR(cfg.pir_gpio, cfg.simulate)
    pir.open()
    pir.close()
    return f"GPIO{cfg.pir_gpio} opened"


def _siren(cfg: Config) -> str:
    siren = Siren(True, cfg.siren_gpio, cfg.siren_active_high, cfg.siren_max_sec, cfg.simulate)
    siren.open()  # opens with the relay off; never sounds it
    siren.close()
    return f"GPIO{cfg.siren_gpio} opened (siren not sounded)"


def _siren_power(cfg: Config) -> str:
    """Reads the feedback wire with the relay off. It can only catch a relay stuck ON
    here: a wire that is fine and a loose one both read "no power" while the siren is
    off. The Test siren button on the web page checks the whole path."""
    siren = Siren(True, cfg.siren_gpio, cfg.siren_active_high, cfg.siren_max_sec, cfg.simulate)
    power = SirenPower(siren, cfg.siren_feedback_gpio, cfg.siren_feedback_active_high,
                       cfg.siren_feedback_sec, cfg.simulate)
    siren.open()  # holds the relay off while reading
    try:
        power.open()
        time.sleep(0.2)
        powered = power.powered
    finally:
        power.close()
        siren.close()
    if powered:
        raise RuntimeError(f"GPIO{cfg.siren_feedback_gpio} shows 12 V at the siren while the relay is off: "
                           "the relay may be stuck ON, or the feedback wire is on the wrong side of the relay")
    return (f"GPIO{cfg.siren_feedback_gpio} shows no power with the relay off, as it should. "
            "Press Test siren on the web page to check the wire with the siren on")


def _siren_supply(cfg: Config) -> str:
    supply = SupplyPower(cfg.siren_supply_gpio, cfg.siren_feedback_active_high, cfg.siren_feedback_sec, cfg.simulate)
    supply.open()
    try:
        time.sleep(0.2)
        powered = supply.powered
    finally:
        supply.close()
    if not powered:
        raise RuntimeError(f"GPIO{cfg.siren_supply_gpio}: {SupplyPower.REASON} (or the wire to GPIO{cfg.siren_supply_gpio} is loose)")
    return f"GPIO{cfg.siren_supply_gpio} shows 12 V from the adapter"


def _network(cfg: Config) -> str:
    st = netwatch.read_state(cfg.network_state_file)
    if st is None:
        raise RuntimeError("the network watchdog isn't running: sudo systemctl status garagecam-netwatch")
    age = time.time() - float(st.get("updated", 0))
    if age > max(180, 3 * float(st.get("interval_sec", 30))):
        raise RuntimeError(f"the network watchdog last checked {age / 60:.0f} min ago: "
                           "sudo systemctl status garagecam-netwatch")
    if st.get("mode") == "wifi":
        conn = st.get("wifi_connection")
        raise RuntimeError(f"on the WiFi backup ({conn})" if conn else "wired down and WiFi backup not connected")
    return f"wired ({st.get('detail', '')})"


def _twilio(cfg: Config) -> str:
    if cfg.dry_run:
        return "DRY_RUN is on: texts are only logged, credentials not checked"
    from twilio.rest import Client

    acct = Client(cfg.twilio_account_sid, cfg.twilio_auth_token).api.v2010.accounts(cfg.twilio_account_sid).fetch()
    return f"account {acct.status}"


def _email(cfg: Config) -> str:
    if cfg.dry_run:
        return "DRY_RUN is on: emails are only logged, mail server not checked"
    Mailer(cfg).login_check()
    return f"signed in to {cfg.smtp_host} as {cfg.smtp_user or '(no login)'}; sends to {', '.join(cfg.alert_emails)}"


def check_parts(cfg: Config, out=print) -> int:
    """Try each part once and print OK or FAIL for it. Returns 0 if all are OK."""
    checks = [("Storage", "storage", _storage), ("Temperature sensor", "temp", _temp),
              ("Camera", "camera", _camera)]
    if cfg.motion_source != "camera":
        checks.append(("Motion sensor (PIR)", "pir", _pir))
    if cfg.siren_enabled:
        checks.append(("Siren relay", "siren", _siren))
        if cfg.siren_feedback_gpio is not None:
            checks.append(("Siren power (feedback wire)", "siren_power", _siren_power))
        if cfg.siren_supply_gpio is not None:
            checks.append(("Siren 12 V adapter", "siren_supply", _siren_supply))
    if cfg.netwatch_enabled and not cfg.simulate:
        checks.append(("Wired network (UniFi bridge)", "network", _network))
    checks.append(("Twilio", "twilio", _twilio))
    if Mailer(cfg).enabled:
        checks.append(("Email", "email", _email))
    else:
        out("  --    Email: off (set SMTP_HOST and ALERT_EMAILS in .env to turn it on)")
    if cfg.backup_enabled:
        checks.append(("Off-site backup (Cloudflare R2)", "backup", backup.check))
    else:
        out("  --    Off-site backup: off (set the R2_ settings in .env to turn it on)")

    failed = 0
    busy = False
    for label, part, fn in checks:
        try:
            out(f"  OK    {label}: {fn(cfg)}")
        except Exception as err:
            failed += 1
            reason = explain(err, part)
            busy = busy or "in use by another program" in reason
            out(f"  FAIL  {label}: {reason}")
            log.debug("%s check failed", label, exc_info=True)
    if busy:
        out("Some parts are in use. Stop the service first: sudo systemctl stop garagecam")
    out("All parts OK." if not failed else f"{failed} part(s) not working. The service still runs without them.")
    return 1 if failed else 0


def _test_picture(cfg: Config, out) -> tuple[Path | None, str]:
    """A fresh picture for a test message, or (None, note) if the camera can't."""
    picture, note = None, ""
    try:
        storage = Storage(cfg.data_dir, cfg.retention_days, cfg.min_free_gb)
        cam = make_camera(cfg)
        try:
            cam.start()
            time.sleep(1)
            picture = cam.snapshot(storage.snapshot_path("test"))
        finally:
            cam.close()
    except Exception as err:
        reason = explain(err, "camera")
        note = f" (No picture: {reason}.)"
        out(f"No picture: {reason}")
    return picture, note


def send_test_text(cfg: Config, out=print) -> int:
    """Send one test text (no email), with a picture if the camera can take one."""
    notifier = Notifier(cfg, cfg.data_dir)
    picture, note = _test_picture(cfg, out)
    queued: list[str] = []
    notifier.text("Garage cam test text." + note, picture, accepted=queued, email=False)
    return _queued_report(queued, cfg.alert_numbers, out)


def send_test_email(cfg: Config, out=print) -> int:
    """Send one test email (no text), with the picture attached if the camera can take one."""
    notifier = Notifier(cfg, cfg.data_dir)
    if not notifier.mailer.enabled:
        out("Email is off: set SMTP_HOST and ALERT_EMAILS in .env.")
        return 1
    picture, note = _test_picture(cfg, out)
    emailed = _watch_email(notifier)
    link = notifier.link_for(picture)
    notifier.email("Garage cam test email." + note, picture, [("Picture", link)] if link else None)
    return _email_report(notifier, emailed, out)


# --------------------------------------------------------------------------- readings


def _try(label: str, part: str, fn, out):
    try:
        return fn()
    except Exception as err:
        out(f"  FAIL  {label}: {explain(err, part)}")
        return None


def read_sensors(cfg: Config, watch: bool = False, interval: float = 2.0,
                 count: int | None = None, out=print) -> int:
    """Print a reading from each sensor; with watch, a new line every interval
    seconds until Ctrl+C. Returns 1 if any sensor couldn't be read."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(cfg.timezone)
    failed = False

    sensor = _try("Temperature sensor", "temp",
                  lambda: make_sensor(cfg.temp_sensor, cfg.temp_i2c_address, cfg.data_dir), out)
    pir = None
    if cfg.motion_source != "camera":
        pir = PIR(cfg.pir_gpio, cfg.simulate)
        if _try("Motion sensor (PIR)", "pir", lambda: pir.open() or True, out) is None:
            pir = None
    failed = sensor is None or (cfg.motion_source != "camera" and pir is None)

    def camera_picture():
        storage = Storage(cfg.data_dir, cfg.retention_days, cfg.min_free_gb)
        cam = make_camera(cfg)
        try:
            cam.start()
            time.sleep(1)
            return cam.snapshot(storage.snapshot_path("check"))
        finally:
            cam.close()

    pic = _try("Camera", "camera", camera_picture, out)
    if pic is None:
        failed = True
    else:
        out(f"  OK    Camera: picture saved to {pic}")

    n = 0
    try:
        while True:
            fields = [f"{datetime.now(tz):%I:%M:%S %p}".lstrip("0")]
            if sensor is not None:
                try:
                    r = sensor.read()
                    hum = f"  humidity {r.humidity:.0f}%" if r.humidity is not None else ""
                    fields.append(f"temp {r.temp_f:.1f}°F{hum}")
                except Exception as err:
                    failed = True
                    fields.append(f"temp FAIL ({explain(err, 'temp')})")
            if pir is not None:
                fields.append("PIR: MOTION" if pir.active(within_sec=interval) else "PIR: no motion")
            out("  " + "  |  ".join(fields))
            n += 1
            if not watch or (count is not None and n >= count):
                break
            time.sleep(interval)
    except KeyboardInterrupt:
        pass
    finally:
        if pir is not None:
            pir.close()
    return 1 if failed else 0


# --------------------------------------------------------------------------- texts


def send_plain_text(cfg: Config, message: str, out=print) -> int:
    """Send exactly this message to the alert numbers, no picture."""
    queued: list[str] = []
    notifier = Notifier(cfg, cfg.data_dir)
    emailed = _watch_email(notifier)
    notifier.text(message, accepted=queued)
    return _queued_report(queued, cfg.alert_numbers, out) | _email_report(notifier, emailed, out)


def _watch_email(notifier) -> list:
    """Collects (ok, error) from the notifier's email, for _email_report."""
    results: list = []
    notifier.mailer.on_result = lambda ok, err: results.append((ok, err))
    return results


def _email_report(notifier, results: list, out) -> int:
    if not notifier.mailer.enabled:
        return 0
    if results and results[-1][0]:
        out(f"Email sent to {', '.join(notifier.cfg.alert_emails)}.")
        return 0
    err = results[-1][1] if results else "not attempted"
    out(f"Email NOT sent: {err}")
    return 1


def _queued_report(queued: list[str], numbers: list[str], out) -> int:
    failed = [n for n in numbers if n not in queued]
    out(f"Twilio queued it for {len(queued)} of {len(numbers)} number(s)"
        + (f"; NOT accepted for {', '.join(failed)}." if failed else "."))
    out("Queued means Twilio accepted it; it is not yet confirmed delivered.")
    return 0 if queued and not failed else 1


def _service_maybe_sending(err, out) -> int:
    out(f"The running service didn't answer in time ({err}). It may still be sending the "
        "daily check, so it wasn't sent again from here. Check your phone, or: "
        "journalctl -u garagecam -n 50")
    return 1


def send_daily_check(cfg: Config, out=print) -> int:
    """Send the noon daily check now. Asks the running service to send it (its own
    24 h numbers and picture); only if nothing is listening (connection refused)
    does it build the check here, so it is never sent twice."""
    import json
    import socket
    import urllib.error
    import urllib.request

    host = "127.0.0.1" if cfg.web_host in ("0.0.0.0", "") else cfg.web_host
    url = f"http://{host}:{cfg.web_port}/daily-check"
    try:
        req = urllib.request.Request(url, data=b"", method="POST", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as resp:
            result = json.loads(resp.read())
        out("Asked the running service to send the daily check.")
        return _queued_report(result.get("queued", []), cfg.alert_numbers, out)
    except urllib.error.HTTPError as err:
        out(f"The running service answered with an error ({err.code}); nothing more was tried. "
            "See: journalctl -u garagecam -n 50")
        return 1
    except urllib.error.URLError as err:
        if not isinstance(err.reason, ConnectionRefusedError):
            return _service_maybe_sending(err.reason, out)
        out("The service isn't running; building the daily check here.")
    except ConnectionRefusedError:
        out("The service isn't running; building the daily check here.")
    except (TimeoutError, socket.timeout, OSError, ValueError) as err:
        return _service_maybe_sending(err, out)

    from .app import GarageCam

    gc = GarageCam(cfg)
    try:
        if gc.health.is_ok("camera"):
            try:
                gc.camera.start()
                time.sleep(1)
            except Exception as err:
                gc.health.fail("camera", explain(err, "camera"))
        if gc.sensor is not None:
            try:
                reading = gc.sensor.read()
                gc.temps.add(reading)
                gc.health.ok("temp")
                gc.minute_temps.append((reading.ts, reading.temp_f))
            except Exception as err:
                gc.health.fail("temp", explain(err))
        if gc.watch_network:
            gc._check_network(time.time())
        text = gc.daily_text(gc.status())
        picture = gc.snapshot("daily")
        queued = gc.deliver_daily(text, picture, list(cfg.alert_numbers))
        out(text)
        return _queued_report(queued, cfg.alert_numbers, out)
    finally:
        gc.stop()
