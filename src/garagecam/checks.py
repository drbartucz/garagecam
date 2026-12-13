"""Command line checks: --check-config tries each part once, --test-text sends a text.

Neither one needs the whole app, so a missing sensor or a pin held by the running
service shows up as one FAIL line instead of a traceback.
"""

from __future__ import annotations

import logging
import tempfile
import time
from pathlib import Path

from .camera import make_camera
from .config import Config
from .gpio import PIR, Siren
from .health import explain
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


def _twilio(cfg: Config) -> str:
    if cfg.dry_run:
        return "DRY_RUN is on: texts are only logged, credentials not checked"
    from twilio.rest import Client

    acct = Client(cfg.twilio_account_sid, cfg.twilio_auth_token).api.v2010.accounts(cfg.twilio_account_sid).fetch()
    return f"account {acct.status}"


def check_parts(cfg: Config, out=print) -> int:
    """Try each part once and print OK or FAIL for it. Returns 0 if all are OK."""
    checks = [("Storage", "storage", _storage), ("Temperature sensor", "temp", _temp),
              ("Camera", "camera", _camera)]
    if cfg.motion_source != "camera":
        checks.append(("Motion sensor (PIR)", "pir", _pir))
    if cfg.siren_enabled:
        checks.append(("Siren relay", "siren", _siren))
    checks.append(("Twilio", "twilio", _twilio))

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


def send_test_text(cfg: Config, out=print) -> int:
    """Send one test text, with a picture if the camera can take one."""
    notifier = Notifier(cfg, cfg.data_dir)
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
    sent = notifier.text("Garage cam test text." + note, picture)
    out(f"Sent to {sent} of {len(cfg.alert_numbers)} number(s).")
    return 0 if sent else 1
