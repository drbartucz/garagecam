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
