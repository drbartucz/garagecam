"""MOTION_ALERT_LEVEL and TEMP_ALERT_LEVEL: 0 none, 1 text, 2 email, 3 both."""

import time
from types import SimpleNamespace

import pytest

from garagecam.alarm import AlarmManager
from garagecam.config import Config, ConfigError, alert_channels
from garagecam.notify import Notifier

from test_motion_stages import make_gc, motion, settle
from test_notify_alarm import FakeNotifier, FakeSiren, wait_for

SIM = {"SIMULATE": "true", "ALERT_PHONE_NUMBERS": "+16125551111"}


def test_channels():
    assert [alert_channels(n) for n in range(4)] == [(False, False), (True, False), (False, True), (True, True)]


def test_defaults_and_bad_values(tmp_path):
    cfg = Config.from_env({**SIM, "DATA_DIR": str(tmp_path)})
    assert (cfg.motion_alert_level, cfg.temp_alert_level) == (1, 3)
    cfg = Config.from_env({**SIM, "DATA_DIR": str(tmp_path), "MOTION_ALERT_LEVEL": "0", "TEMP_ALERT_LEVEL": "2"})
    assert (cfg.motion_alert_level, cfg.temp_alert_level) == (0, 2)
    with pytest.raises(ConfigError, match="MOTION_ALERT_LEVEL"):
        Config.from_env({**SIM, "DATA_DIR": str(tmp_path), "MOTION_ALERT_LEVEL": "4"})
    with pytest.raises(ConfigError, match="TEMP_ALERT_LEVEL"):
        Config.from_env({**SIM, "DATA_DIR": str(tmp_path), "TEMP_ALERT_LEVEL": "-1"})


@pytest.mark.parametrize("level,texts,emails", [(0, 0, 0), (1, 1, 0), (2, 0, 1), (3, 1, 1)])
def test_notifier_alert_routes(tmp_path, monkeypatch, level, texts, emails):
    n = Notifier(Config.from_env({**SIM, "DATA_DIR": str(tmp_path)}), tmp_path)
    sent = {"text": [], "email": []}
    monkeypatch.setattr(n, "_send_texts", lambda body, *a: sent["text"].append(body) or 1)
    monkeypatch.setattr(n, "email", lambda body, *a, **k: sent["email"].append(body) or True)
    n.alert("Hot", level=level)
    assert len(sent["text"]) == texts and len(sent["email"]) == emails


# ----------------------------------------------------------------------------- motion


def make_motion(tmp_path, monkeypatch, level):
    gc, texts, _ = make_gc(tmp_path, monkeypatch, MOTION_ALERT_LEVEL=str(level))
    emails = []
    monkeypatch.setattr(gc.notifier, "email", lambda body, *a, **k: emails.append(body) or True)
    return gc, texts, emails


def run_motion(gc):
    motion(gc, time.time(), 25)
    gc._end_clip()
    settle(gc)


def test_motion_default_is_text_only(tmp_path, monkeypatch):
    gc, texts, emails = make_motion(tmp_path, monkeypatch, 1)
    run_motion(gc)
    assert len(texts) == 3 and emails == []


def test_motion_email_only(tmp_path, monkeypatch):
    gc, texts, emails = make_motion(tmp_path, monkeypatch, 2)
    run_motion(gc)
    assert texts == [] and len(emails) == 3
    assert "Reply SIREN" not in emails[0]  # nothing to reply to


def test_motion_level_0_saves_clip_sends_nothing(tmp_path, monkeypatch):
    gc, texts, emails = make_motion(tmp_path, monkeypatch, 0)
    run_motion(gc)
    assert texts == [] and emails == []
    day = next((tmp_path / "clips").iterdir())
    assert any(p.name.endswith("_motion.mp4") for p in day.iterdir())


# ----------------------------------------------------------------------------- temperature alarm


def make_alarm():
    cfg = SimpleNamespace(calls_enabled=True, call_numbers=["+1"], call_repeat_min=1, call_max_rounds=1000)
    n, s = FakeNotifier(), FakeSiren()
    return AlarmManager(cfg, n, s), n, s


def test_alarm_email_only_still_calls_and_sounds():
    am, n, s = make_alarm()
    st = am.trigger("high", "Hot", level=2)
    assert s.is_on and wait_for(lambda: n.emails and n.calls)
    assert n.texts == [] and "reply OK" not in n.emails[0] and "Acknowledge" in n.emails[0]
    assert am.acknowledge("+1", alarm_id=st.id)
    assert n.texts == [] and "acknowledged by +1" in n.emails[-1]


def test_alarm_level_0_sends_nothing_but_calls_and_siren_go_on():
    am, n, s = make_alarm()
    st = am.trigger("high", "Hot", level=0)
    assert s.is_on and wait_for(lambda: n.calls)
    am.acknowledge("+1", alarm_id=st.id)
    time.sleep(0.05)
    assert n.texts == [] and n.emails == []


def test_temp_event_level_0_not_sent(tmp_path, monkeypatch):
    pytest.importorskip("numpy")
    from garagecam.app import GarageCam
    from garagecam.temperature import TempEvent
    gc = GarageCam(Config.from_env({**SIM, "DATA_DIR": str(tmp_path), "TEMP_ALERT_LEVEL": "0"}))
    sent = []
    monkeypatch.setattr(gc.notifier, "alert", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(gc, "snapshot", lambda kind: None)
    gc._handle_temp_event(TempEvent(kind="low", message="Cold", temp_f=10, rate_f_per_min=0, escalate=False))
    time.sleep(0.1)
    assert sent == []
