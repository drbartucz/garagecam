import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from garagecam.app import GarageCam, daily_check_due
from garagecam.config import Config
from garagecam.storage import Storage
from garagecam.web import create_app

CHI = ZoneInfo("America/Chicago")


def test_daily_due():
    before = datetime(2026, 12, 5, 11, 59, tzinfo=CHI)
    after = datetime(2026, 12, 5, 12, 0, 30, tzinfo=CHI)
    assert not daily_check_due(before, None, "12:00")
    assert daily_check_due(after, "2026-12-04", "12:00")
    assert not daily_check_due(after, "2026-12-05", "12:00")


def test_prune(tmp_path):
    st = Storage(tmp_path, retention_days=30, min_free_gb=0)
    old = tmp_path / "clips" / "2026-10-01" / "120000_motion.mp4"
    new = tmp_path / "clips" / "2026-12-05" / "120000_motion.mp4"
    for p in (old, new):
        p.parent.mkdir(parents=True)
        p.write_bytes(b"x")
    t = time.time() - 31 * 86400
    os.utime(old, (t, t))
    assert st.prune() == 1
    assert new.exists() and not old.parent.exists()


def test_simulated_app_end_to_end(tmp_path):
    import pytest
    pytest.importorskip("numpy")  # the simulated camera draws frames with NumPy
    cfg = Config.from_env({"SIMULATE": "true", "DATA_DIR": str(tmp_path),
                           "PUBLIC_BASE_URL": "https://garagecam.example", "MEDIA_SIGNING_SECRET": "s",
                           "ALERT_PHONE_NUMBERS": "+16125551111", "TEMP_POLL_SEC": "0.05",
                           "HEALTHCHECK_URL": ""})
    gc = GarageCam(cfg)
    gc.start()
    try:
        time.sleep(0.3)
        assert gc.status()["temp_f"] is not None
        client = create_app(gc).test_client()
        assert client.get("/").status_code == 200
        assert client.get("/api/status").json["sensor_ok"]

        # Daily-check picture link works without login and rejects tampering.
        pic = gc.snapshot("daily")
        link = gc.notifier.link_for(pic)
        path = link.replace("https://garagecam.example", "")
        assert client.get(path).status_code == 200
        assert client.get(path.replace("s=", "s=0")).status_code == 404

        # Force a high temperature: alarm goes active, web ack silences it.
        (tmp_path / "sim_temp_f").write_text("160")
        for _ in range(50):
            if gc.alarm.active:
                break
            time.sleep(0.05)
        assert gc.alarm.active and gc.siren.is_on
        assert client.post("/twilio/ack?alarm=" + gc.alarm.current.id, data={"Digits": "1", "To": "+16125551111"}).status_code == 200
        assert not gc.alarm.active and not gc.siren.is_on
        assert "daily check" in gc.daily_text(gc.status())
    finally:
        gc.stop()


def test_siren_by_text_reply_and_web(tmp_path):
    cfg = Config.from_env({"SIMULATE": "true", "DATA_DIR": str(tmp_path),
                           "PUBLIC_BASE_URL": "https://garagecam.example", "MEDIA_SIGNING_SECRET": "s",
                           "ALERT_PHONE_NUMBERS": "+16125551111", "HEALTHCHECK_URL": ""})
    gc = GarageCam(cfg)  # not started: only the web app and siren are exercised
    try:
        client = create_app(gc).test_client()
        sms = lambda frm, body: client.post("/twilio/sms", data={"From": frm, "Body": body})

        r = sms("+19995550000", "SIREN")  # unknown sender: ignored, no reply
        assert r.status_code == 200 and b"<Message>" not in r.data and not gc.siren.is_on
        assert b"SIREN" in sms("+16125551111", "hello").data  # help reply
        assert b"<Message>" not in sms("+16125551111", "STOP").data  # Twilio's own keyword
        assert b"Nothing is sounding" in sms("+16125551111", "off").data

        sms("+16125551111", "Siren!")
        assert gc.siren.is_on and not gc.alarm.active
        sms("+16125551111", "OFF")
        assert not gc.siren.is_on

        assert b"Sound siren" in client.get("/").data
        client.post("/siren-on", headers={"Origin": "https://evil.example"})
        assert not gc.siren.is_on  # cross-site POST refused
        assert client.post("/siren-on", headers={"Origin": "http://localhost"}).status_code == 302
        assert gc.siren.is_on and b"Stop siren" in client.get("/").data
        client.post("/siren-off", headers={"Origin": "https://garagecam.example"})
        assert not gc.siren.is_on
    finally:
        gc.stop()


def test_data_dir_on_unmounted_drive_is_refused(tmp_path, monkeypatch):
    import pytest
    from garagecam import storage as storage_mod
    if os.name != "posix":
        pytest.skip("mount check is Linux only")
    mnt = tmp_path / "mnt"
    (mnt / "ssd").mkdir(parents=True)  # empty mount folder, no drive in it
    with pytest.raises(OSError, match="no drive is mounted"):
        storage_mod.check_mounted(mnt / "ssd" / "garagecam", roots=(str(mnt),))
    real = os.path.ismount
    monkeypatch.setattr(storage_mod.os.path, "ismount", lambda p: str(p) == str(mnt / "ssd") or real(p))
    storage_mod.check_mounted(mnt / "ssd" / "garagecam", roots=(str(mnt),))  # mounted: fine
    storage_mod.check_mounted(tmp_path / "garagecam-data", roots=(str(mnt),))  # not under /mnt: fine


def test_voice_ack_tells_the_truth_when_off_fails(tmp_path):
    from test_notify_alarm import PausableRelay
    cfg = Config.from_env({"SIMULATE": "true", "DATA_DIR": str(tmp_path), "ALERT_PHONE_NUMBERS": "+16125551111",
                           "CALLS_ENABLED": "false", "HEALTHCHECK_URL": ""})
    gc = GarageCam(cfg)
    gc.notifier.text = lambda *a, **k: 1
    try:
        relay = gc.siren._dev = PausableRelay()
        client = create_app(gc).test_client()
        st = gc.alarm.trigger("high", "Hot")
        relay.refuse_off = True
        r = client.post("/twilio/ack?alarm=" + st.id, data={"Digits": "1", "To": "+16125551111"})
        assert b"may still be sounding" in r.data and b"The siren is off" not in r.data
        assert gc.siren.state == "uncertain" and relay.powered
        relay.refuse_off = False
        assert gc.siren.off()  # the relay takes OFF again
        st = gc.alarm.trigger("high", "Hot again")
        assert gc.siren.is_on and relay.powered
        r = client.post("/twilio/ack?alarm=" + st.id, data={"Digits": "1", "To": "+16125551111"})
        assert b"The siren is off" in r.data and not relay.powered
    finally:
        gc.stop()
