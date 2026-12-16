"""Camera: live MJPEG stream, snapshots, motion detection frames and motion clips.

Pi Camera Module 3 (NoIR) through picamera2:
  * main stream (1280x720 by default) -> H.264 encoder -> CircularOutput2, which keeps
    the last few seconds in memory so each clip starts before the motion did.
  * lores stream (640x360, YUV420) -> hardware MJPEG encoder for the live view, and
    its brightness plane is used for motion detection.
  * a pre-callback burns the date and time (overlay.py) into both streams, so the
    live view, clips and snapshots all carry it.
"""

from __future__ import annotations

import io
import logging
import threading
import time
from pathlib import Path

from .overlay import make_overlay

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # numpy is imported where it's used, so tests run without it
    import numpy as np

log = logging.getLogger(__name__)

LORES = (640, 360)


class FrameBuffer(io.BufferedIOBase):
    """Holds the latest JPEG frame and wakes up anyone streaming it."""

    def __init__(self):
        self.frame: bytes | None = None
        self.condition = threading.Condition()

    def write(self, buf) -> int:
        with self.condition:
            self.frame = bytes(buf)
            self.condition.notify_all()
        return len(buf)

    def wait_frame(self, timeout: float = 5.0) -> bytes | None:
        with self.condition:
            self.condition.wait(timeout)
            return self.frame


class Camera:
    def __init__(self):
        self.stream = FrameBuffer()

    def start(self) -> None: ...
    def stop(self) -> None: ...
    def close(self) -> None: self.stop()
    def motion_frame(self) -> np.ndarray: raise NotImplementedError
    def snapshot(self, path: Path) -> Path: raise NotImplementedError
    def start_clip(self, path: Path) -> None: raise NotImplementedError
    def stop_clip(self) -> None: raise NotImplementedError

    def split_clip(self, path: Path) -> None:
        """Close the clip being recorded and go on recording into path."""
        raise NotImplementedError


class NoCamera(Camera):
    """Stand-in while the real camera can't be opened. The live view stays blank."""

    def __init__(self, reason: str):
        super().__init__()
        self.reason = reason

    def motion_frame(self) -> np.ndarray:
        raise RuntimeError(f"camera not working: {self.reason}")

    def snapshot(self, path: Path) -> Path:
        raise RuntimeError(f"camera not working: {self.reason}")

    def start_clip(self, path: Path) -> None: ...
    def stop_clip(self) -> None: ...
    def split_clip(self, path: Path) -> None: ...


class PiCamera(Camera):
    def __init__(self, cfg):
        super().__init__()
        from libcamera import Transform
        from picamera2 import Picamera2

        self.cfg = cfg
        self.picam2 = Picamera2()
        config = self.picam2.create_video_configuration(
            main={"size": (cfg.video_width, cfg.video_height), "format": "RGB888"},
            lores={"size": LORES, "format": "YUV420"},
            controls={"FrameRate": cfg.video_fps},
            transform=Transform(hflip=cfg.camera_hflip, vflip=cfg.camera_vflip),
        )
        self.picam2.configure(config)
        self._lock = threading.Lock()
        self._recording = False
        self.overlay = make_overlay(cfg)
        self._stamp_failed = False
        if self.overlay is not None:
            self.picam2.pre_callback = self._stamp

    def _stamp(self, request) -> None:
        """Runs on every frame before the encoders and captures see it."""
        from picamera2 import MappedArray

        try:
            with MappedArray(request, "main") as m:
                self.overlay.apply(m.array, self.cfg.video_width, self.cfg.video_height)
            with MappedArray(request, "lores") as m:
                self.overlay.apply(m.array, LORES[0], LORES[1])  # Y plane of YUV420
        except Exception:
            if not self._stamp_failed:  # log once, keep the video going without it
                self._stamp_failed = True
                log.exception("Timestamp overlay failed; video continues without it")

    def start(self) -> None:
        from picamera2.encoders import H264Encoder, MJPEGEncoder
        from picamera2.outputs import CircularOutput2, FileOutput

        self.picam2.start()
        try:
            # Continuous autofocus on Camera Module 3.
            from libcamera import controls
            self.picam2.set_controls({"AfMode": controls.AfModeEnum.Continuous})
        except Exception:
            log.info("Autofocus not available on this camera")

        self.h264 = H264Encoder(bitrate=4_000_000, repeat=True, iperiod=self.cfg.video_fps)
        self.circular = CircularOutput2(buffer_duration_ms=int(self.cfg.clip_pre_sec * 1000))
        self.picam2.start_encoder(self.h264, self.circular, name="main")

        self.mjpeg = MJPEGEncoder(bitrate=3_000_000)
        self.picam2.start_encoder(self.mjpeg, FileOutput(self.stream), name="lores")
        log.info("Camera started")

    def stop(self) -> None:
        try:
            self.stop_clip()
            self.picam2.stop_encoder()
            self.picam2.stop()
        except Exception:
            log.exception("Camera stop")

    def close(self) -> None:
        """Stop and let go of the camera so a fresh PiCamera can open it."""
        try:
            self.stop()
        finally:
            try:
                self.picam2.close()
            except Exception:
                pass

    def motion_frame(self) -> np.ndarray:
        yuv = self.picam2.capture_array("lores")
        gray = yuv[: LORES[1], : LORES[0]]  # brightness (Y) plane only
        if self.overlay is not None:
            gray = self.overlay.blank(gray.copy())  # the ticking clock isn't motion
        return gray

    def snapshot(self, path: Path) -> Path:
        from PIL import Image

        path.parent.mkdir(parents=True, exist_ok=True)
        rgb = self.picam2.capture_array("main")
        # picamera2 "RGB888" arrays are BGR in memory; flip to RGB for Pillow.
        Image.fromarray(rgb[:, :, ::-1]).save(path, "JPEG", quality=80)
        return path

    def start_clip(self, path: Path) -> None:
        from picamera2.outputs import PyavOutput

        with self._lock:
            if self._recording or not hasattr(self, "circular"):
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            self.circular.open_output(PyavOutput(str(path)))
            self._recording = True
            log.info("Recording clip %s", path)

    def stop_clip(self) -> None:
        with self._lock:
            if self._recording:
                self.circular.close_output()
                self._recording = False

    def split_clip(self, path: Path) -> None:
        # The circular buffer runs CLIP_PRE_SEC behind: frames it still holds go
        # to the new file (from its first keyframe, at most 1 s later), so the
        # two parts meet with no repeat and a gap under a second.
        from picamera2.outputs import PyavOutput

        with self._lock:
            if not self._recording:
                return
            self.circular.close_output()
            path.parent.mkdir(parents=True, exist_ok=True)
            self.circular.open_output(PyavOutput(str(path)))
            log.info("Clip continues in %s", path)


class SimCamera(Camera):
    """Fake camera for testing on a PC: draws a moving box with a timestamp."""

    def __init__(self, cfg):
        super().__init__()
        self.cfg = cfg
        self._running = False
        self._clip: Path | None = None
        self._clip_start = 0.0
        self.force_motion_until = 0.0  # set by tests or the web page in simulate mode
        self.overlay = make_overlay(cfg)

    def _frame(self) -> np.ndarray:
        import numpy as np

        w, h = LORES
        img = np.full((h, w), 60, dtype=np.uint8)
        img += (np.random.default_rng().integers(0, 4, (h, w))).astype(np.uint8)
        if time.time() < self.force_motion_until:
            x = int(time.time() * 200) % (w - 100)
            img[100:250, x : x + 100] = 220
        return img

    def _jpeg(self) -> bytes:
        from PIL import Image, ImageDraw

        gray = self._frame()
        if self.overlay is not None:
            self.overlay.apply(gray)
        img = Image.fromarray(gray).convert("RGB")
        ImageDraw.Draw(img).text((10, LORES[1] - 20), "SIMULATED", fill=(255, 255, 0))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=70)
        return buf.getvalue()

    def start(self) -> None:
        self._running = True

        def loop():
            while self._running:
                self.stream.write(self._jpeg())
                time.sleep(0.2)

        threading.Thread(target=loop, name="sim-camera", daemon=True).start()

    def stop(self) -> None:
        self._running = False
        self.stop_clip()

    def motion_frame(self) -> np.ndarray:
        return self._frame()

    def snapshot(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self._jpeg())
        return path

    def start_clip(self, path: Path) -> None:
        if self._clip is None:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._clip, self._clip_start = path, time.time()

    def stop_clip(self) -> None:
        if self._clip is not None:
            self._clip.write_bytes(b"simulated clip, %.1f s" % (time.time() - self._clip_start))
            self._clip = None

    def split_clip(self, path: Path) -> None:
        if self._clip is not None:
            self.stop_clip()
            self.start_clip(path)


def make_camera(cfg) -> Camera:
    return SimCamera(cfg) if cfg.camera == "sim" else PiCamera(cfg)


# --------------------------------------------------------------------------- motion


class MotionDetector:
    """Frame differencing on a downscaled brightness image.

    Motion = more than area_pct percent of pixels changed by more than
    pixel_threshold since the previous frame. Big whole-frame changes (lights
    switching, the IR illuminator kicking in, auto-exposure jumps) are ignored.
    """

    def __init__(self, pixel_threshold: int = 25, area_pct: float = 1.0, ignore_above_pct: float = 60.0):
        self.pixel_threshold = pixel_threshold
        self.area_pct = area_pct
        self.ignore_above_pct = ignore_above_pct
        self._prev: np.ndarray | None = None
        self.last_changed_pct = 0.0

    def update(self, gray: np.ndarray) -> bool:
        import numpy as np

        small = gray[::4, ::4].astype(np.int16)
        prev, self._prev = self._prev, small
        if prev is None or prev.shape != small.shape:
            return False
        changed = np.abs(small - prev) > self.pixel_threshold
        pct = float(changed.mean() * 100.0)
        self.last_changed_pct = pct
        return self.area_pct <= pct < self.ignore_above_pct
