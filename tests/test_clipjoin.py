from fractions import Fraction

import pytest

av = pytest.importorskip("av")
np = pytest.importorskip("numpy")

from garagecam.clipjoin import join_clips  # noqa: E402


def make_clip(path, frames, fps=15, shade=0):
    # Like the Pi's hardware H.264: no B-frames, so packets come in display order.
    codec = "libx264" if "libx264" in av.codecs_available else "mpeg4"
    with av.open(str(path), "w", format="mp4") as out:
        s = out.add_stream(codec, rate=fps, options={"bf": "0"})
        s.codec_context.width, s.codec_context.height, s.codec_context.pix_fmt = 64, 48, "yuv420p"
        for i in range(frames):
            img = np.full((48, 64, 3), (shade + i * 3) % 255, dtype=np.uint8)
            for pkt in s.encode(av.VideoFrame.from_ndarray(img, format="rgb24")):
                out.mux(pkt)
        for pkt in s.encode():
            out.mux(pkt)


def stats(path):
    with av.open(str(path)) as c:
        s = c.streams.video[0]
        frames = list(c.decode(s))
        return len(frames), float(frames[-1].pts * s.time_base), [f.pts for f in frames]


def test_join_two_parts(tmp_path):
    a, b, out = tmp_path / "a.mp4", tmp_path / "b.mp4", tmp_path / "full.mp4"
    make_clip(a, 30)
    make_clip(b, 45, shade=100)
    join_clips([a, b], out)
    n, last, pts = stats(out)
    assert n == 75
    assert pts == sorted(pts) and len(set(pts)) == len(pts)  # in order, no overlap
    steps = {b - a for a, b in zip(pts, pts[1:])}
    assert len(steps) == 1  # evenly spaced, so no gap where the parts meet
    assert 4.7 < last < 5.1  # 75 frames at 15 fps
    assert not (tmp_path / "full.joining.mp4").exists()


def test_join_failure_leaves_no_output(tmp_path):
    a = tmp_path / "a.mp4"
    make_clip(a, 10)
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(b"not a video")
    with pytest.raises(Exception):
        join_clips([a, bad], tmp_path / "full.mp4")
    assert not (tmp_path / "full.mp4").exists()
