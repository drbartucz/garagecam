"""The three-stage motion alert: now, first clip, full clip."""

import time

import pytest

from garagecam import app as app_mod
from garagecam.config import Config


def make_gc(tmp_path, monkeypatch, **extra):
    pytest.importorskip("numpy")
    from garagecam.app import GarageCam
    env = {"SIMULATE": "true", "DATA_DIR": str(tmp_path), "ALERT_PHONE_NUMBERS": "+16125551111",
           "PUBLIC_BASE_URL": "https://garagecam.example", "MEDIA_SIGNING_SECRET": "s",
           "HEALTHCHECK_URL": "", **extra}
    gc = GarageCam(Config.from_env(env))
    texts = []
    monkeypatch.setattr(gc.notifier, "text", lambda body, picture=None, **k: texts.append(body))
    monkeypatch.setattr(gc, "snapshot", lambda kind: None)
    joins = []

    def fake_join(parts, out):
        joins.append([p.name for p in parts])
        out.write_bytes(b"".join(p.read_bytes() for p in parts))
        return out
    monkeypatch.setattr(app_mod, "join_clips", fake_join)
    return gc, texts, joins


def motion(gc, t, seconds, step=1.0):
    """Drive the motion state machine as the loop would, with fake times."""
    gc.motion_active = True
    gc._start_clip(t)
    now = t
    while now < t + seconds:
        now += step
        gc._maybe_split(now)
    return now


def settle(gc):
    gc._msgs.join()


def test_three_stages(tmp_path, monkeypatch):
    gc, texts, joins = make_gc(tmp_path, monkeypatch)
    t = time.time()
    motion(gc, t, 25)
    gc._end_clip()
    settle(gc)
    assert len(texts) == 3
    assert texts[0].startswith("Motion in the garage at") and "Live: https://garagecam.example" in texts[0]
    assert "first 10 seconds. Clip: https://garagecam.example/m/clips/" in texts[1] and "_first.mp4" in texts[1]
    assert "has stopped" in texts[2] and "Full clip: https://garagecam.example/m/clips/" in texts[2]
    assert "_motion.mp4?" in texts[2] and "Live:" in texts[2]
    assert joins and joins[0][0].endswith("_first.mp4") and joins[0][1].endswith("_rest.mp4")
    day = next((tmp_path / "clips").iterdir())
    names = sorted(p.name for p in day.iterdir())
    assert any(n.endswith("_motion.mp4") for n in names) and not any("_rest" in n for n in names)


def test_short_motion_skips_first_clip_message(tmp_path, monkeypatch):
    gc, texts, joins = make_gc(tmp_path, monkeypatch)
    motion(gc, time.time(), 5)
    gc._end_clip()
    settle(gc)
    assert len(texts) == 2 and "Full clip" in texts[1] and not joins
    day = next((tmp_path / "clips").iterdir())
    assert [p.name.endswith("_motion.mp4") for p in day.iterdir()] == [True]  # first part renamed


def test_cooldown_clip_sends_nothing(tmp_path, monkeypatch):
    gc, texts, _ = make_gc(tmp_path, monkeypatch)
    t = time.time()
    motion(gc, t, 3)
    gc._end_clip()
    motion(gc, t + 60, 20)
    gc._end_clip()
    settle(gc)
    assert len(texts) == 2  # only the first event's alert and full clip


def test_max_length_says_still_going(tmp_path, monkeypatch):
    gc, texts, _ = make_gc(tmp_path, monkeypatch, CLIP_MAX_SEC="60")
    t = time.time()
    motion(gc, t, 61, step=5)
    gc._end_clip(hit_max=True)
    settle(gc)
    assert "still going" in texts[-1] and "10 min pause" in texts[-1]


def test_join_failure_sends_rest(tmp_path, monkeypatch):
    gc, texts, _ = make_gc(tmp_path, monkeypatch)

    def broken(parts, out):
        raise RuntimeError("bad mp4")
    monkeypatch.setattr(app_mod, "join_clips", broken)
    motion(gc, time.time(), 20)
    gc._end_clip()
    settle(gc)
    assert "Rest of the clip" in texts[-1] and "_rest.mp4" in texts[-1]


def test_no_camera_sends_only_the_alert(tmp_path, monkeypatch):
    gc, texts, _ = make_gc(tmp_path, monkeypatch)
    from garagecam.camera import NoCamera
    gc.camera = NoCamera("unplugged")
    motion(gc, time.time(), 20)
    gc._end_clip()
    settle(gc)
    assert len(texts) == 1


def test_first_clip_off(tmp_path, monkeypatch):
    gc, texts, joins = make_gc(tmp_path, monkeypatch, FIRST_CLIP_SEC="0")
    motion(gc, time.time(), 20)
    gc._end_clip()
    settle(gc)
    assert len(texts) == 2 and "Full clip" in texts[1] and not joins


def test_duration_text():
    assert app_mod._duration(42) == "42 s"
    assert app_mod._duration(85) == "1 min 25 s"
    assert app_mod._duration(300) == "5 min"


def test_first_clip_setting_checked():
    from garagecam.config import ConfigError
    with pytest.raises(ConfigError):
        Config.from_env({"SIMULATE": "true", "FIRST_CLIP_SEC": "300", "CLIP_MAX_SEC": "300"})
    cfg = Config.from_env({"SIMULATE": "true"})
    assert (cfg.first_clip_sec, cfg.clip_post_sec, cfg.clip_max_sec) == (10, 30, 300)
