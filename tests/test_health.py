import errno
import threading
import time

import pytest

import garagecam.app as app_mod
import garagecam.checks as checks_mod
from garagecam.app import GarageCam
from garagecam.checks import check_parts, send_test_text
from garagecam.config import Config
from garagecam.gpio import Siren
from garagecam.health import Health, explain
from garagecam.web import create_app

I2C_GONE = OSError(getattr(errno, "EREMOTEIO", 121), "Remote I/O error")  # 121 on Linux; Windows has no name for it


def sim_cfg(tmp_path, **extra):
    env = {"SIMULATE": "true", "DATA_DIR": str(tmp_path), "ALERT_PHONE_NUMBERS": "+16125551111",
           "TEMP_POLL_SEC": "0.02", "HEALTH_TEXT_GAP_MIN": "0", "HEALTHCHECK_URL": ""}
    env.update(extra)
    return Config.from_env(env)


def fake_text(sent):
    """Notifier.text stand-in: records (body, picture) and accepts every number."""
    def text(self, body, picture=None, numbers=None, accepted=None, email=True):
        sent.append((body, picture))
        if accepted is not None:
            accepted.extend(numbers if numbers is not None else self.cfg.alert_numbers)
        return 1
    return text


def capture_texts(gc):
    sent = []
    def text(body, picture=None, numbers=None, accepted=None, email=True):
        sent.append(body)
        if accepted is not None:
            accepted.extend(numbers if numbers is not None else gc.cfg.alert_numbers)
        return 1

    gc.notifier.text = text
    return sent


def wait_for(cond, timeout=2.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def test_health_texts_once_per_change_with_gap():
    now = [1000.0]
    h = Health(min_gap_sec=600, clock=lambda: now[0])
    h.add("temp", "Temperature sensor")
    h.add("camera", "Camera")
    fmt = lambda ts: "3:10 PM"
    assert h.pending_text(fmt) is None

    h.fail("temp", "no answer on I2C")
    msg = h.pending_text(fmt)
    assert "NOT WORKING: Temperature sensor since 3:10 PM (no answer on I2C)" in msg
    assert "Still working: Camera" in msg
    assert h.pending_text(fmt) is None  # no repeats

    h.ok("temp")
    now[0] += 60
    assert h.pending_text(fmt) is None  # flapping: wait out the gap
    now[0] += 600
    assert h.pending_text(fmt) == "Garage cam: Working again: Temperature sensor."

    # Fails and recovers inside the gap: nothing to report.
    h.fail("temp", "x")
    now[0] += 10
    h.ok("temp")
    now[0] += 600
    assert h.pending_text(fmt) is None


def test_health_reminders_only_when_asked():
    now = [0.0]
    h = Health(min_gap_sec=0, clock=lambda: now[0])
    h.add("temp", "Temperature sensor", remind_sec=3600)
    h.add("pir", "PIR")
    h.fail("temp", "gone")
    h.fail("pir", "gone")
    assert h.pending_text(str)
    now[0] += 1800
    assert h.pending_text(str) is None
    now[0] += 1800
    msg = h.pending_text(str)
    assert "Temperature sensor" in msg and "PIR" not in msg


def test_explain_gives_plain_reasons():
    assert "I2C" in explain(I2C_GONE)
    assert "I2C" in explain(ValueError("No I2C device at address: 0x44"))
    assert "service already running" in explain(RuntimeError("GPIO busy"))
    assert "camera" in explain(IndexError("list index out of range"), "camera")


def test_missing_sensor_keeps_running_and_reports(tmp_path, monkeypatch):
    def broken(*a, **k):
        raise I2C_GONE

    real = app_mod.make_sensor
    monkeypatch.setattr(app_mod, "make_sensor", broken)
    gc = GarageCam(sim_cfg(tmp_path))
    sent = capture_texts(gc)
    gc.start()
    try:
        assert not gc.sensor_ok and gc.health.is_ok("camera")
        gc.flush_health()
        assert len(sent) == 1 and "NOT WORKING: Temperature sensor (SIM)" in sent[0] and "I2C" in sent[0]
        s = gc.status()
        assert s["temp_f"] is None and not s["sensor_ok"]
        daily = gc.daily_text(s)
        assert "NOT WORKING: Temperature sensor" in daily and "Temperature sensor NOT reading" in daily
        assert b"Not working" in create_app(gc).test_client().get("/").data

        # Wire it back up: the next retry opens it and the first reading clears it.
        monkeypatch.setattr(app_mod, "make_sensor", real)
        gc._retry_failed(time.time())
        assert wait_for(lambda: gc.sensor_ok)
        gc.flush_health()
        assert sent[-1] == "Garage cam: Working again: Temperature sensor (SIM)."
        assert "All parts working." in gc.daily_text(gc.status())
    finally:
        gc.stop()


def test_sensor_that_stops_reading_is_reported_and_reopened(tmp_path, monkeypatch):
    gc = GarageCam(sim_cfg(tmp_path, SENSOR_FAIL_COUNT="3"))
    sent = capture_texts(gc)

    def dead():
        raise I2C_GONE

    gc.sensor.read = dead
    gc.start()
    try:
        assert wait_for(lambda: not gc.sensor_ok)
        assert gc.sensor is None  # dropped so the retry opens it fresh
        gc.flush_health()
        assert "NOT WORKING: Temperature sensor" in sent[-1]
        gc._retry_failed(time.time())
        assert wait_for(lambda: gc.sensor_ok)
    finally:
        gc.stop()


def test_busy_siren_pin_does_not_crash(tmp_path, monkeypatch):
    def busy(self):
        raise RuntimeError("GPIO busy")

    monkeypatch.setattr(Siren, "open", busy)
    monkeypatch.setattr(Siren, "needs_hardware", property(lambda self: self.enabled))  # act like a real Pi
    gc = GarageCam(sim_cfg(tmp_path, PUBLIC_BASE_URL="https://garagecam.example", MEDIA_SIGNING_SECRET="s"))
    sent = capture_texts(gc)
    try:
        assert not gc.health.is_ok("siren") and not gc.siren.working
        gc.flush_health()
        assert "Siren relay" in sent[-1] and "service already running" in sent[-1]
        r = create_app(gc).test_client().post("/twilio/sms", data={"From": "+16125551111", "Body": "SIREN"})
        assert b"relay is not working" in r.data
    finally:
        gc.stop()


def test_unusable_data_dir_falls_back(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("not a folder")
    gc = GarageCam(sim_cfg(tmp_path, DATA_DIR=str(blocker / "data")))
    try:
        assert not gc.health.is_ok("storage")
        assert "garagecam-data" in str(gc.cfg.data_dir)
        gc.storage.log_event("test")  # still works on the fallback folder
        assert not gc.health.is_ok("storage")
    finally:
        gc.stop()


def test_motion_uses_the_working_source(tmp_path):
    gc = GarageCam(sim_cfg(tmp_path, MOTION_SOURCE="both"))
    try:
        assert gc.motion_source() == "both"
        gc.health.fail("pir", "x")
        assert gc.motion_source() == "camera"
        gc.health.ok("pir")
        gc.health.fail("camera", "x")
        assert gc.motion_source() == "pir"
        gc.health.fail("pir", "x")
        assert gc.motion_source() == "none"
    finally:
        gc.stop()


def test_check_config_lists_each_part(tmp_path, monkeypatch):
    pytest.importorskip("numpy")  # the simulated camera draws frames with NumPy
    lines = []
    assert check_parts(sim_cfg(tmp_path), out=lines.append) == 0
    assert any("OK    Temperature sensor" in line for line in lines)
    assert lines[-1] == "All parts OK."

    def broken(*a, **k):
        raise I2C_GONE

    monkeypatch.setattr(checks_mod, "make_sensor", broken)
    lines.clear()
    assert check_parts(sim_cfg(tmp_path), out=lines.append) == 1
    assert any(line.startswith("  FAIL  Temperature sensor: no answer on I2C") for line in lines)
    assert any("OK    Camera" in line for line in lines)


def test_test_text_without_camera(tmp_path, monkeypatch):
    def busy(cfg):
        raise RuntimeError("Device or resource busy")

    monkeypatch.setattr(checks_mod, "make_camera", busy)
    lines = []
    assert send_test_text(sim_cfg(tmp_path), out=lines.append) == 0
    assert "No picture" in lines[0] and "service already running" in lines[0]


def test_read_sensors_prints_each_reading(tmp_path):
    pytest.importorskip("numpy")  # the simulated camera draws frames with NumPy
    lines = []
    assert checks_mod.read_sensors(sim_cfg(tmp_path), watch=True, interval=0.01, count=2,
                                   out=lines.append) == 0
    readings = [line for line in lines if "temp " in line]
    assert len(readings) == 2 and "°F" in readings[0] and "PIR: no motion" in readings[0]
    assert any("picture saved" in line for line in lines)


def test_read_sensors_reports_a_missing_sensor(tmp_path, monkeypatch):
    def broken(*a, **k):
        raise I2C_GONE

    monkeypatch.setattr(checks_mod, "make_sensor", broken)
    lines = []
    assert checks_mod.read_sensors(sim_cfg(tmp_path), out=lines.append) == 1
    assert any("FAIL  Temperature sensor: no answer on I2C" in line for line in lines)


def test_plain_text_is_only_the_message(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(checks_mod.Notifier, "text",
                        fake_text(sent))
    assert checks_mod.send_plain_text(sim_cfg(tmp_path), "Hello garage", out=lambda *_: None) == 0
    assert sent == [("Hello garage", None)]


def test_daily_check_without_service(tmp_path, monkeypatch):
    pytest.importorskip("numpy")  # the simulated camera draws frames with NumPy
    sent = []
    monkeypatch.setattr(checks_mod.Notifier, "text",
                        fake_text(sent))
    # A logged temperature from earlier today counts toward the 24 h range.
    from garagecam.storage import Storage
    Storage(tmp_path).log_temp(40.0, 50.0)
    lines = []
    cfg = sim_cfg(tmp_path, WEB_PORT="1")  # nothing listens there
    assert checks_mod.send_daily_check(cfg, out=lines.append) == 0
    assert "isn't running" in lines[0]
    body, picture = sent[0]
    assert body.startswith("Garage daily check. All parts working. Temp")
    assert "(24h 40-" in body and picture is not None


def test_daily_check_asks_the_running_service(tmp_path):
    import threading
    from werkzeug.serving import make_server

    gc = GarageCam(sim_cfg(tmp_path))
    sent = capture_texts(gc)
    server = make_server("127.0.0.1", 0, create_app(gc))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        lines = []
        cfg = sim_cfg(tmp_path, WEB_PORT=str(server.server_port))
        assert checks_mod.send_daily_check(cfg, out=lines.append) == 0
        assert lines[0] == "Asked the running service to send the daily check."
        assert lines[1] == "Twilio queued it for 1 of 1 number(s)."
        assert len(sent) == 1 and sent[0].startswith("Garage daily check.")
    finally:
        server.shutdown()
        gc.stop()


def test_stuck_camera_gives_no_picture_instead_of_hanging(tmp_path, monkeypatch):
    import garagecam.app as app_mod
    monkeypatch.setattr(app_mod, "SNAPSHOT_TIMEOUT_SEC", 0.2)
    gc = GarageCam(sim_cfg(tmp_path))
    release = threading.Event()
    gc.health.ok("camera")
    gc.camera.snapshot = lambda path: release.wait(10)
    try:
        t0 = time.time()
        assert gc.snapshot("daily") is None and time.time() - t0 < 1
        assert not gc.health.is_ok("camera")
    finally:
        release.set()
        gc.stop()
