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
        self._pin, self._active_high, self._simulate = pin, active_high, simulate
        self._dev = None
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self.on_since: float | None = None

    @property
    def needs_hardware(self) -> bool:
        return self.enabled and not self._simulate

    @property
    def working(self) -> bool:
        """False when the relay should be there but its pin couldn't be opened."""
        return not self.needs_hardware or self._dev is not None

    def open(self) -> None:
        """Claim the relay pin. Raises if it can't (e.g. pin busy); call again to retry."""
        if not self.needs_hardware or self._dev is not None:
            return
        from gpiozero import OutputDevice

        self._dev = OutputDevice(self._pin, active_high=self._active_high, initial_value=False)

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
            elif self.needs_hardware:
                log.error("Siren relay is not working, so the siren can't sound")
            if self.on_since is None:
                self.on_since = time.time()
            log.warning("Siren ON for up to %.0f s", seconds)
            self._timer = threading.Timer(seconds, self.off)
            self._timer.daemon = True
            self._timer.start()

    def close(self) -> None:
        self.off()
        if self._dev is not None:
            try:
                self._dev.close()
            except Exception:
                pass
            self._dev = None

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
        self._pin, self._simulate = pin, simulate
        self._dev = None

    @property
    def working(self) -> bool:
        return self._simulate or self._dev is not None

    def open(self) -> None:
        """Claim the PIR pin. Raises if it can't; call again to retry."""
        if self._simulate or self._dev is not None:
            return
        from gpiozero import MotionSensor

        self._dev = MotionSensor(self._pin)
        self._dev.when_motion = self._fired

    def close(self) -> None:
        if self._dev is not None:
            try:
                self._dev.close()
            except Exception:
                pass
            self._dev = None

    def _fired(self) -> None:
        self.last_motion = time.time()

    def active(self, within_sec: float = 2.0) -> bool:
        if self._dev is not None and self._dev.motion_detected:
            self.last_motion = time.time()
        return time.time() - self.last_motion <= within_sec
