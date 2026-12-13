"""Siren relay and PIR sensor, with stand-ins for running off the Pi."""

from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger(__name__)


OFF_RETRY_SEC = 5  # how often to retry a relay that refused OFF


class Siren:
    """Relay that powers a 12 V siren. Never left on longer than max_sec.

    If the relay refuses OFF, the siren counts as possibly still sounding
    (off_failed), the fault is reported through on_result, and OFF is retried
    every OFF_RETRY_SEC until the relay takes it."""

    def __init__(self, enabled: bool, pin: int, active_high: bool, max_sec: float, simulate: bool):
        self.enabled = enabled
        self.max_sec = max_sec
        self._pin, self._active_high, self._simulate = pin, active_high, simulate
        self._dev = None
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._started_mono = 0.0  # time.monotonic() when the current run started
        self._deadline = 0.0  # time.monotonic() when the current run must stop
        self.on_result = None  # called with (ok, error, "on" or "off") after the relay is switched
        self.on_since: float | None = None
        self.off_failed = False  # the relay refused OFF: it may still be sounding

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
        """True while sounding, and while an OFF hasn't been accepted by the relay."""
        return self.on_since is not None or self.off_failed

    @property
    def state(self) -> str:
        """on, off, or uncertain (the relay refused OFF; it is being retried)."""
        if self.off_failed:
            return "uncertain"
        return "on" if self.on_since is not None else "off"

    def on(self, seconds: float | None = None) -> bool:
        return self._on(seconds, test=False)

    def test(self, seconds: float = 3.0) -> bool:
        """Short test beep. Refused while the siren is sounding (or might be), so a
        test can't change the shutoff time of a real alarm."""
        return self._on(seconds, test=True)

    def _on(self, seconds: float | None, test: bool) -> bool:
        """Sound the siren. Returns True only if the relay took the command.

        One continuous run never lasts longer than max_sec from when it first turned
        on: another on() while it is sounding can move the shutoff later (so an alarm
        that starts during a 3 s test still gets its full time), but never past that cap.
        """
        if not self.enabled:
            return False
        seconds = min(seconds or self.max_sec, self.max_sec)
        with self._lock:
            if test and self.is_on:
                return False
            if self.off_failed:
                # The relay refused OFF and OFF is being retried. Don't touch the
                # relay or the timers: the run still ends at its first deadline,
                # however many ON commands come in, once the relay takes OFF.
                log.error("Siren ON refused: the relay hasn't taken an earlier OFF yet (still retrying)")
                return False
            if self._dev is None and self.needs_hardware:
                log.error("Siren relay is not working, so the siren can't sound")
                return False
            try:
                if self._dev:
                    self._dev.on()
            except Exception as err:
                log.exception("Siren relay refused ON")
                self._report(False, err, "on")
                return False
            self._report(True, None, "on")
            now = time.monotonic()
            if self.on_since is None:  # a new run
                self.on_since = time.time()
                self._started_mono = now
                self._deadline = 0.0
            deadline = min(max(self._deadline, now + seconds), self._started_mono + self.max_sec)
            if deadline > self._deadline:
                self._deadline = deadline
                self._set_timer(deadline - now, self._expire, deadline)
            log.warning("Siren ON, stops in %.0f s", self._deadline - now)
            return True

    def off(self) -> bool:
        """Turn the siren off. Returns False if the relay refused (it is retried)."""
        with self._lock:
            return self._off_locked()

    def close(self) -> None:
        self.off()
        with self._lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None
        if self._dev is not None:
            try:
                self._dev.close()
            except Exception:
                pass
            self._dev = None

    # -- internals (call with self._lock held)

    def _set_timer(self, delay: float, fn, *args) -> None:
        if self._timer:
            self._timer.cancel()
        self._timer = threading.Timer(delay, fn, args=args)
        self._timer.daemon = True
        self._timer.start()

    def _report(self, ok: bool, err, command: str) -> None:
        if self.on_result:
            try:
                self.on_result(ok, err, command)
            except Exception:
                log.exception("Siren result callback failed")

    def _expire(self, deadline: float) -> None:
        with self._lock:
            if self._deadline == deadline and self.on_since is not None and not self.off_failed:
                self._off_locked()
            # otherwise a later on() or an off() replaced this timer

    def _retry_off(self) -> None:
        with self._lock:
            if self.off_failed:
                self._off_locked()

    def _off_locked(self) -> bool:
        was_on = self.is_on
        if self._timer:
            self._timer.cancel()
            self._timer = None
        try:
            if self._dev:
                self._dev.off()
        except Exception as err:
            if not self.off_failed:
                log.exception("Siren relay refused OFF; the siren may still be sounding. "
                              "Retrying every %d s", OFF_RETRY_SEC)
                self._report(False, err, "off")
            self.off_failed = True
            self._set_timer(OFF_RETRY_SEC, self._retry_off)
            return False
        if self.off_failed:
            log.warning("Siren relay took OFF after earlier failures")
        if self.off_failed or was_on:
            self._report(True, None, "off")
        if was_on:
            log.warning("Siren OFF")
        self.off_failed = False
        self.on_since = None
        self._deadline = 0.0
        return True


POWER_POLL_SEC = 0.2  # how often the siren feedback wire is read

NO_POWER = "no_power"
STUCK_ON = "stuck_on"
POWER_REASONS = {
    NO_POWER: ("the siren was switched ON but got no 12 V power. Check that the 12 V adapter "
               "is plugged in, and the wires from the adapter through the relay to the siren"),
    STUCK_ON: ("the siren has 12 V power while it should be off, so the relay may be stuck ON "
               "and the siren sounding. Unplug the 12 V adapter to silence it"),
}


class SirenPower:
    """Feedback wire from the siren's + terminal (after the relay) to a GPIO input,
    so the Pi can see whether the siren really has 12 V, not just that it set the
    relay pin.

    check() compares the wire with what the siren should be doing. A mismatch has
    to last settle_sec before it counts (the relay takes a few ms to switch):
    ON with no power means the relay didn't close or the 12 V is missing; OFF with
    power means a stuck relay. While the siren is off and silent the wire reads the
    same whether all is well, the 12 V adapter is unplugged, or the wire is loose,
    so a "no power" fault clears only once the siren gets power on a later ON (for
    example the web page's Test siren button)."""

    def __init__(self, siren, pin: int, active_high: bool, settle_sec: float, simulate: bool):
        self.siren = siren
        self.settle_sec = settle_sec
        self._pin, self._active_high, self._simulate = pin, active_high, simulate
        self._dev = None
        self._seen: str | None = None  # what the last reading showed: ok, NO_POWER or STUCK_ON
        self._seen_since = 0.0
        self.fault: str | None = None  # NO_POWER or STUCK_ON once reported
        self._reported = False  # has check() returned a result yet

    @property
    def working(self) -> bool:
        return self._simulate or self._dev is not None

    def open(self) -> None:
        """Claim the feedback pin. Raises if it can't; call again to retry."""
        if self._simulate or self._dev is not None:
            return
        from gpiozero import DigitalInputDevice

        # Resistor divider: high = powered, weak pull-down so a loose wire reads
        # "no power". Optocoupler pulling the pin to ground: low = powered, pull-up.
        self._dev = DigitalInputDevice(self._pin, pull_up=not self._active_high)

    def close(self) -> None:
        if self._dev is not None:
            try:
                self._dev.close()
            except Exception:
                pass
            self._dev = None

    @property
    def powered(self) -> bool | None:
        """True if the siren has 12 V now; None if the pin isn't open."""
        if self._simulate:
            return self.siren.state == "on"
        if self._dev is None:
            return None
        return bool(self._dev.value)

    def check(self, now: float) -> tuple[bool, str] | None:
        """Call every POWER_POLL_SEC with time.monotonic(). Returns (ok, reason) when
        the verdict changes (and the first time it settles), otherwise None."""
        powered, state = self.powered, self.siren.state
        if powered is None or state == "uncertain":
            seen = None  # no reading, or the relay refused OFF and is being retried
        elif state == "on":
            seen = "ok" if powered else NO_POWER
        else:
            seen = STUCK_ON if powered else "ok"
            if seen == "ok" and self.fault == NO_POWER:
                seen = None  # silent while off proves nothing about the 12 V
        if seen != self._seen:
            self._seen, self._seen_since = seen, now
            return None
        if seen is None or now - self._seen_since < self.settle_sec:
            return None
        fault = None if seen == "ok" else seen
        if self._reported and fault == self.fault:
            return None
        self.fault, self._reported = fault, True
        return (fault is None, POWER_REASONS.get(fault, ""))


class SupplyPower:
    """Feedback wire from the 12 V adapter's + (before the relay) to a GPIO input,
    so an unplugged or dead adapter is noticed right away, not only when the siren
    is needed. check() returns (ok, reason) when the reading has changed and held
    for settle_sec (and the first time it settles), otherwise None."""

    REASON = ("no 12 V from the siren's power adapter, so the siren can't sound. "
              "Check that the 12 V adapter is plugged in and its outlet has power")

    def __init__(self, pin: int, active_high: bool, settle_sec: float, simulate: bool):
        self.settle_sec = settle_sec
        self._pin, self._active_high, self._simulate = pin, active_high, simulate
        self._dev = None
        self._seen: bool | None = None
        self._seen_since = 0.0
        self.ok: bool | None = None  # last reported: True powered, False missing

    @property
    def working(self) -> bool:
        return self._simulate or self._dev is not None

    def open(self) -> None:
        if self._simulate or self._dev is not None:
            return
        from gpiozero import DigitalInputDevice

        self._dev = DigitalInputDevice(self._pin, pull_up=not self._active_high)

    def close(self) -> None:
        if self._dev is not None:
            try:
                self._dev.close()
            except Exception:
                pass
            self._dev = None

    @property
    def powered(self) -> bool | None:
        if self._simulate:
            return True
        if self._dev is None:
            return None
        return bool(self._dev.value)

    def check(self, now: float) -> tuple[bool, str] | None:
        seen = self.powered
        if seen != self._seen:
            self._seen, self._seen_since = seen, now
            return None
        if seen is None or now - self._seen_since < self.settle_sec or seen == self.ok:
            return None
        self.ok = seen
        return (seen, "" if seen else self.REASON)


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
