from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from garagecam.config import Config, ConfigError
from garagecam.overlay import TimestampOverlay, stamp_text

np = pytest.importorskip("numpy")
pytest.importorskip("PIL")

CHI = ZoneInfo("America/Chicago")


def test_stamp_text_12_hour_central():
    assert stamp_text(datetime(2026, 12, 16, 23, 24, 49, tzinfo=CHI)) == "Wed Dec 16, 2026  11:24:49 PM CST"
    assert stamp_text(datetime(2026, 7, 4, 0, 5, 1, tzinfo=CHI)) == "Sat Jul 4, 2026  12:05:01 AM CDT"
    assert stamp_text(datetime(2026, 7, 4, 12, 0, 0, tzinfo=CHI)) == "Sat Jul 4, 2026  12:00:00 PM CDT"


def test_utc_clock_shown_in_central():
    from datetime import timezone
    ov = TimestampOverlay(clock=lambda: datetime(2026, 12, 16, 18, 0, 0, tzinfo=timezone.utc))
    assert ov.text() == "Wed Dec 16, 2026  12:00:00 PM CST"


@pytest.mark.parametrize("pos", ["top-left", "top-right", "bottom-left", "bottom-right"])
def test_box_fits_and_draws_on_colour_and_yuv(pos):
    ov = TimestampOverlay(position=pos)
    for w, h in ((1280, 720), (640, 360)):
        x0, y0, x1, y1 = ov.rect(w, h)
        assert 0 <= x0 < x1 <= w and 0 <= y0 < y1 <= h
        assert (x0 < w / 2) == pos.endswith("left") and (y0 < h / 2) == pos.startswith("top")

    rgb = np.full((720, 1280, 3), 128, np.uint8)
    ov.apply(rgb)
    x0, y0, x1, y1 = ov.rect(1280, 720)
    box = rgb[y0:y1, x0:x1]
    assert box.max() == 255 and box.min() == 0  # white text on black
    outside = rgb.copy(); outside[y0:y1, x0:x1] = 128
    assert (outside == 128).all()  # nothing drawn outside the box

    # YUV420 lores with stride padding: only the Y plane rows get the box.
    yuv = np.full((360 * 3 // 2, 768), 128, np.uint8)
    ov.apply(yuv, 640, 360)
    x0, y0, x1, y1 = ov.rect(640, 360)
    assert yuv[y0:y1, x0:x1].max() == 255
    assert (yuv[360:] == 128).all()


def test_box_same_size_every_second_and_blank_hides_clock():
    t = [datetime(2026, 12, 16, 9, 59, 59, tzinfo=CHI)]
    ov = TimestampOverlay(clock=lambda: t[0])
    a = np.full((360, 640), 50, np.uint8); ov.apply(a)
    t[0] = datetime(2026, 12, 16, 10, 0, 0, tzinfo=CHI)
    b = np.full((360, 640), 50, np.uint8); ov.apply(b)
    assert (a != b).any()  # the time changed
    assert (ov.blank(a.copy()) == ov.blank(b.copy())).all()  # but motion detection can't see it


def test_motion_detector_ignores_ticking_clock():
    from garagecam.camera import MotionDetector
    t = [datetime(2026, 12, 16, 9, 59, 59, tzinfo=CHI)]
    ov = TimestampOverlay(clock=lambda: t[0], scale=2)
    md = MotionDetector(area_pct=0.1)
    for second in range(5):
        t[0] = datetime(2026, 12, 16, 10, 0, second, tzinfo=CHI)
        f = np.full((360, 640), 60, np.uint8)
        ov.apply(f)
        assert md.update(ov.blank(f)) is False


def test_sim_camera_snapshot_has_stamp(tmp_path):
    from garagecam.camera import SimCamera
    from PIL import Image
    cfg = Config.from_env({"SIMULATE": "true"})
    cam = SimCamera(cfg)
    img = np.asarray(Image.open(cam.snapshot(tmp_path / "s.jpg")).convert("L"))
    x0, y0, x1, y1 = cam.overlay.rect(640, 360)
    assert img[y0:y1, x0:x1].max() > 200 and img[y0:y1, x0:x1].min() < 40


def test_overlay_settings():
    cfg = Config.from_env({"SIMULATE": "true"})
    assert cfg.timestamp_overlay and cfg.timestamp_position == "top-left" and cfg.timestamp_scale == 1.0
    off = Config.from_env({"SIMULATE": "true", "TIMESTAMP_OVERLAY": "false"})
    from garagecam.camera import SimCamera
    assert SimCamera(off).overlay is None
    for bad in ({"TIMESTAMP_POSITION": "middle"}, {"TIMESTAMP_SCALE": "0"}, {"TIMESTAMP_SCALE": "nan"}):
        with pytest.raises(ConfigError):
            Config.from_env({"SIMULATE": "true", **bad})
