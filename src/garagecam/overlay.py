"""Date and time burned into the camera picture.

The same stamp goes on every frame of both camera streams, so it shows on the
live view (lores -> MJPEG), in saved clips (main -> H.264) and in pictures
(snapshots of main, which the MMS and daily-check texts use).

Example: "Wed Dec 16, 2026  11:24:49 PM CST" in TIMEZONE (America/Chicago).

The stamp is white text on a black box of fixed size. It is drawn with Pillow
only when the text changes (once a second, per frame size) and then copied into
each frame with a NumPy slice, so it costs almost nothing per frame.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np

log = logging.getLogger(__name__)

POSITIONS = ("top-left", "top-right", "bottom-left", "bottom-right")

# Widest stamp the format can make, used to size the box so it never changes.
_WIDEST = "Wed Sep 30, 2026  12:59:59 PM CDT"

FONT_FILES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",  # Pi OS: fonts-dejavu-core
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",
    "C:/Windows/Fonts/consolab.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
)


def stamp_text(now: datetime) -> str:
    """12-hour clock with AM/PM and the time zone (CST or CDT)."""
    hour = now.hour % 12 or 12
    return (f"{now:%a %b} {now.day}, {now.year}  "
            f"{hour}:{now:%M:%S} {'AM' if now.hour < 12 else 'PM'} {now.tzname() or ''}").rstrip()


def _font(px: int):
    from PIL import ImageFont

    for path in FONT_FILES:
        try:
            return ImageFont.truetype(path, px)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=px)  # Pillow 10.1+
    except TypeError:
        log.warning("No TrueType font found (apt install fonts-dejavu-core): timestamp will be tiny")
        return ImageFont.load_default()


class TimestampOverlay:
    def __init__(self, timezone: str = "America/Chicago", position: str = "top-left",
                 scale: float = 1.0, clock=None):
        if position not in POSITIONS:
            raise ValueError(f"position must be one of {POSITIONS}")
        self.tz = ZoneInfo(timezone)
        self.position = position
        self.scale = scale
        self._clock = clock or (lambda: datetime.now(self.tz))
        self._lock = threading.Lock()
        self._fonts: dict[int, object] = {}
        self._patches: dict[tuple[int, int], tuple[str, "np.ndarray"]] = {}

    def text(self) -> str:
        return stamp_text(self._clock().astimezone(self.tz))

    # ---------------------------------------------------------------- geometry

    def _font_px(self, height: int) -> int:
        # 720p -> 30 px text, 360p live view -> 16 px.
        return max(12, round(height / 24 * self.scale))

    def _box_size(self, height: int) -> tuple[int, int, int]:
        """(box width, box height, padding) for a frame this many pixels tall."""
        from PIL import Image, ImageDraw

        px = self._font_px(height)
        font = self._get_font(px)
        left, top, right, bottom = ImageDraw.Draw(Image.new("L", (1, 1))).textbbox((0, 0), _WIDEST, font=font)
        pad = max(3, px // 4)
        return right - left + 2 * pad, bottom - min(top, 0) + 2 * pad, pad

    def _get_font(self, px: int):
        font = self._fonts.get(px)
        if font is None:
            font = self._fonts[px] = _font(px)
        return font

    def rect(self, width: int, height: int) -> tuple[int, int, int, int]:
        """(x0, y0, x1, y1) of the box in a width x height frame."""
        bw, bh, _ = self._box_size(height)
        margin = max(2, height // 90)
        bw, bh = min(bw, width - 2 * margin), min(bh, height - 2 * margin)  # too big: cut off
        x0 = margin if self.position.endswith("left") else width - bw - margin
        y0 = margin if self.position.startswith("top") else height - bh - margin
        x0, y0 = max(0, x0), max(0, y0)
        return x0, y0, x0 + bw, y0 + bh

    # ---------------------------------------------------------------- drawing

    def patch(self, width: int, height: int, text: str | None = None) -> "np.ndarray":
        """The box as a 2-D uint8 brightness image (white text on black)."""
        import numpy as np
        from PIL import Image, ImageDraw

        text = self.text() if text is None else text
        key = (width, height)
        with self._lock:
            cached = self._patches.get(key)
            if cached and cached[0] == text:
                return cached[1]
            x0, y0, x1, y1 = self.rect(width, height)
            _, _, pad = self._box_size(height)
            font = self._get_font(self._font_px(height))
            img = Image.new("L", (x1 - x0, y1 - y0), 0)
            draw = ImageDraw.Draw(img)
            top = draw.textbbox((0, 0), text, font=font)[1]
            draw.text((pad, pad - min(top, 0)), text, fill=255, font=font)
            arr = np.asarray(img, dtype=np.uint8)
            self._patches[key] = (text, arr)
            return arr

    def apply(self, frame: "np.ndarray", width: int | None = None, height: int | None = None) -> None:
        """Draw the stamp into frame, in place.

        frame is (rows, cols) brightness, (rows, cols, 3) colour, or a YUV420
        buffer whose first `height` rows are brightness: pass width and height
        of the picture for that (rows and cols may include padding).
        """
        h = height or frame.shape[0]
        w = width or frame.shape[1]
        x0, y0, x1, y1 = self.rect(w, h)
        p = self.patch(w, h)
        region = frame[y0:y1, x0:x1]
        if region.ndim == 3:
            region[...] = p[:, :, None]
        else:
            region[...] = p

    def blank(self, gray: "np.ndarray") -> "np.ndarray":
        """Fill the stamp's box with a constant so motion detection ignores the ticking clock."""
        h, w = gray.shape[:2]
        x0, y0, x1, y1 = self.rect(w, h)
        gray[y0:y1, x0:x1] = 0
        return gray


def make_overlay(cfg) -> TimestampOverlay | None:
    if not getattr(cfg, "timestamp_overlay", True):
        return None
    return TimestampOverlay(cfg.timezone, getattr(cfg, "timestamp_position", "top-left"),
                            getattr(cfg, "timestamp_scale", 1.0))
