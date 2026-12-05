"""Siren relay and PIR sensor, with stand-ins for running off the Pi."""

from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger(__name__)


class Siren:
    """Relay that powers a 12 V siren. Never left on longer than max_sec."""

    def __init__(self, enabled: bool, pin: int, active_high: bool, max_sec: float, simulate: bool):
        self.enabled = enabled
        self.max_sec = max_sec
        self._dev = None
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self.on_since: float | None = None
        if enabled and not simulate:
            from gpiozero import OutputDevice

            self._dev = OutputDevice(pin, active_high=active_high, initial_value=False)

    @property
    def is_on(self) -> bool:
        return self.on_since is not None

    def on(self, seconds: float | None = None) -> None:
        if not self.enabled:
            return
        seconds = min(seconds or self.max_sec, self.max_sec)
        with self._lock:
            if self._timer:
                self._timer.cancel()
            if self._dev:
                self._dev.on()
            if self.on_since is None:
                self.on_since = time.time()
            log.warning("Siren ON for up to %.0f s", seconds)
            self._timer = threading.Timer(seconds, self.off)
            self._timer.daemon = True
            self._timer.start()

    def off(self) -> None:
        with self._lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None
            if self._dev:
                self._dev.off()
            if self.on_since is not None:
                log.warning("Siren OFF")
            self.on_since = None


class PIR:
    """Passive infrared motion sensor. last_motion is the time it last fired."""

    def __init__(self, pin: int, simulate: bool):
        self.last_motion = 0.0
        self._dev = None
        if not simulate:
            from gpiozero import MotionSensor

            self._dev = MotionSensor(pin)
            self._dev.when_motion = self._fired

    def _fired(self) -> None:
        self.last_motion = time.time()

    def active(self, within_sec: float = 2.0) -> bool:
        if self._dev is not None and self._dev.motion_detected:
            self.last_motion = time.time()
        return time.time() - self.last_motion <= within_sec
