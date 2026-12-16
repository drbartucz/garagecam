"""Blank settings (NAME= in .env) use their defaults, and the list is emailed once per change."""
from types import SimpleNamespace

from garagecam.app import GarageCam
from garagecam.config import Config

BASE = {
    "TWILIO_ACCOUNT_SID": "AC123", "TWILIO_AUTH_TOKEN": "tok", "TWILIO_FROM_NUMBER": "+16125550000",
    "ALERT_PHONE_NUMBERS": "+16125551111",
}
BLANKS = {"TEMP_SENSOR": "", "CAMERA": " ", "MOTION_SOURCE": "", "TIMEZONE": "", "DAILY_CHECK_TIME": "",
          "TIMESTAMP_POSITION": "", "WEB_HOST": "", "HIGH_TEMP_F": "", "LOW_TEMP_F": "", "CAMERA_HFLIP": "",
          "CALL_PHONE_NUMBERS": "", "NETWATCH_FAILS": "", "AUTODEPLOY_TEXT_LEVEL": "", "NETWATCH_WIFI_CONNECTION": ""}


def test_blank_uses_defaults_and_is_listed():
    cfg = Config.from_env({**BASE, **BLANKS})
    assert (cfg.temp_sensor, cfg.camera, cfg.motion_source) == ("sht31", "picamera2", "both")
    assert (cfg.timezone, cfg.daily_check_time) == ("America/Chicago", "12:00")
    assert cfg.timestamp_position == "top-left" and cfg.web_host == "127.0.0.1"
    assert cfg.blank_defaults == {
        "TEMP_SENSOR": "sht31", "CAMERA": "picamera2", "MOTION_SOURCE": "both",
        "TIMEZONE": "America/Chicago", "DAILY_CHECK_TIME": "12:00", "TIMESTAMP_POSITION": "top-left",
        "WEB_HOST": "127.0.0.1", "HIGH_TEMP_F": "150", "LOW_TEMP_F": "off", "CAMERA_HFLIP": "false",
        "CALL_PHONE_NUMBERS": "same as ALERT_PHONE_NUMBERS", "NETWATCH_FAILS": "3", "AUTODEPLOY_TEXT_LEVEL": "2",
        "NETWATCH_WIFI_CONNECTION": "NetworkManager picks"}


def test_missing_or_set_is_not_listed():
    assert Config.from_env(BASE).blank_defaults == {}
    assert Config.from_env({**BASE, "CAMERA": "picamera2", "TIMEZONE": "America/Chicago"}).blank_defaults == {}


def test_simulate_blank_defaults():
    cfg = Config.from_env({"SIMULATE": "true", "TEMP_SENSOR": "", "CAMERA": ""})
    assert cfg.blank_defaults == {"TEMP_SENSOR": "sim", "CAMERA": "sim"}


def test_env_example_parses_with_blanks():
    """Every setting left blank in .env.example works and is listed."""
    import re
    from pathlib import Path
    env = {}
    for line in (Path(__file__).parent.parent / ".env.example").read_text(encoding="utf-8").splitlines():
        m = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line)
        if m:
            env[m.group(1)] = m.group(2)
    env.update(BASE, DRY_RUN="true", PUBLIC_BASE_URL="", SMTP_PASSWORD="x")
    cfg = Config.from_env(env)
    blank = {k for k, v in env.items() if not v.strip()}
    assert blank and blank <= set(cfg.blank_defaults)
    assert "blank" not in {v for k, v in cfg.blank_defaults.items() if k not in ("SMTP_PASSWORD", "SMTP_USER",
                                                                                  "TWILIO_AUTH_TOKEN",
                                                                                  "MEDIA_SIGNING_SECRET")}


class FakeNotifier:
    def __init__(self, ok=True):
        self.ok, self.sent = ok, []

    def email(self, body, picture=None, links=None):
        self.sent.append(body)
        return self.ok


def _cam(tmp_path, blank, ok=True):
    return SimpleNamespace(cfg=SimpleNamespace(blank_defaults=blank, data_dir=tmp_path),
                           notifier=FakeNotifier(ok), BLANK_DEFAULTS_FILE=GarageCam.BLANK_DEFAULTS_FILE)


def test_warning_emailed_once_per_change(tmp_path):
    cam = _cam(tmp_path, {"CAMERA": "picamera2", "TIMEZONE": "America/Chicago"})
    GarageCam._warn_blank_defaults(cam)
    assert len(cam.notifier.sent) == 1
    assert "CAMERA = picamera2\nTIMEZONE = America/Chicago" in cam.notifier.sent[0]
    assert cam.notifier.sent[0].startswith("Garage cam settings warning. These 2 settings")
    GarageCam._warn_blank_defaults(cam)  # restart: same list, no second email
    assert len(cam.notifier.sent) == 1
    cam.cfg.blank_defaults = {"CAMERA": "picamera2"}  # list changed: warn again
    GarageCam._warn_blank_defaults(cam)
    assert len(cam.notifier.sent) == 2
    cam.cfg.blank_defaults = {}  # all filled in: nothing sent, and a later blank warns again
    GarageCam._warn_blank_defaults(cam)
    assert len(cam.notifier.sent) == 2
    cam.cfg.blank_defaults = {"CAMERA": "picamera2"}
    GarageCam._warn_blank_defaults(cam)
    assert len(cam.notifier.sent) == 3


def test_failed_email_retried_next_start(tmp_path):
    cam = _cam(tmp_path, {"CAMERA": "picamera2"}, ok=False)
    GarageCam._warn_blank_defaults(cam)
    cam.notifier.ok = True
    GarageCam._warn_blank_defaults(cam)
    assert len(cam.notifier.sent) == 2


def test_nothing_blank_sends_nothing(tmp_path):
    cam = _cam(tmp_path, {})
    GarageCam._warn_blank_defaults(cam)
    assert cam.notifier.sent == []
