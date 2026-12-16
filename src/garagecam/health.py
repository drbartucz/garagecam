"""Which parts of the garage cam are working, and texts when that changes.

Each part (temperature sensor, camera, PIR, siren relay, storage, Twilio) has a
status here. A part that can't start or stops working is marked failed with a
plain reason, and the app keeps running without it. flush() turns status
changes into one text: "NOT WORKING: ..." when a part fails and "Working
again: ..." when it recovers. A part that flaps is texted at most once per
min_gap_sec; a change in between waits for the next flush after the gap.
"""

from __future__ import annotations

import errno
import logging
import threading
import time
from dataclasses import dataclass

log = logging.getLogger(__name__)

EREMOTEIO = getattr(errno, "EREMOTEIO", 121)  # I2C device gone; 121 on Linux, no name on Windows


@dataclass
class Part:
    name: str
    label: str
    ok: bool = True
    reason: str = ""
    since: float = 0.0
    notified_ok: bool = True  # the state the last text (or startup) reported
    last_text: float = 0.0
    failures: int = 0  # times it has gone from working to failed
    remind_sec: float | None = None  # re-text this often while it stays failed


class Health:
    def __init__(self, min_gap_sec: float = 900.0, clock=time.time):
        self.min_gap_sec = min_gap_sec
        self._clock = clock
        self._lock = threading.Lock()
        self.parts: dict[str, Part] = {}

    def add(self, name: str, label: str, remind_sec: float | None = None) -> None:
        with self._lock:
            self.parts.setdefault(name, Part(name, label, since=self._clock(), remind_sec=remind_sec))

    def ok(self, name: str) -> bool:
        """Mark a part working. Returns True if it was failed before."""
        with self._lock:
            p = self.parts[name]
            if p.ok:
                return False
            p.ok, p.reason, p.since = True, "", self._clock()
        log.warning("%s: working again", p.label)
        return True

    def fail(self, name: str, reason: str) -> bool:
        """Mark a part not working. Returns True if it was working before."""
        with self._lock:
            p = self.parts[name]
            was_ok = p.ok
            if was_ok:
                p.ok, p.since = False, self._clock()
                p.failures += 1
            changed_reason = reason != p.reason
            p.reason = reason
        if was_ok or changed_reason:
            log.error("%s: NOT WORKING: %s", p.label, reason)
        return was_ok

    def is_ok(self, name: str) -> bool:
        p = self.parts.get(name)
        return p is None or p.ok

    @property
    def all_ok(self) -> bool:
        return all(p.ok for p in self.parts.values())

    def problems(self) -> list[Part]:
        return [p for p in self.parts.values() if not p.ok]

    def status(self) -> list[dict]:
        return [{"name": p.name, "label": p.label, "ok": p.ok, "reason": p.reason, "since": p.since}
                for p in self.parts.values()]

    def pending_text(self, fmt_time) -> str | None:
        """The text for changes not yet reported (and reminders that are due), or None.
        Marks them reported."""
        found = self.pending(fmt_time)
        return found[0] if found else None

    def pending(self, fmt_time) -> tuple[str, list[tuple[str, bool, float]]] | None:
        """Like pending_text, but also returns what it marked reported, so a text
        that couldn't be sent can be put back with unsend()."""
        now = self._clock()
        failed, fixed, marked = [], [], []
        with self._lock:
            for p in self.parts.values():
                reminder = (not p.ok and not p.notified_ok and p.remind_sec
                            and now - p.last_text >= p.remind_sec)
                if not reminder and (p.ok == p.notified_ok or now - p.last_text < self.min_gap_sec):
                    continue
                marked.append((p.name, p.notified_ok, p.last_text))
                p.notified_ok, p.last_text = p.ok, now
                if p.ok:
                    fixed.append(p.label)
                else:
                    failed.append(f"{p.label} since {fmt_time(p.since)} ({p.reason})")
        if not failed and not fixed:
            return None
        parts = []
        if failed:
            parts.append("Garage cam problem. NOT WORKING: " + "; ".join(failed) + ".")
        if fixed:
            parts.append(("Garage cam: " if not failed else "") + "Working again: " + ", ".join(fixed) + ".")
        if failed:
            others = [p.label for p in self.parts.values() if p.ok]
            if others:
                parts.append("Still working: " + ", ".join(others) + ".")
        return " ".join(parts), marked

    def unsend(self, marked: list[tuple[str, bool, float]]) -> None:
        """Put back changes whose text couldn't be sent, so the next pending() reports them."""
        with self._lock:
            for name, notified_ok, last_text in marked:
                p = self.parts[name]
                p.notified_ok, p.last_text = notified_ok, last_text

    def settle(self, name: str) -> None:
        """A part that is working again and needs no text about it (Twilio texts,
        right after a text got through)."""
        with self._lock:
            p = self.parts.get(name)
            if p is not None and p.ok:
                p.notified_ok = True


# --------------------------------------------------------------------------- plain reasons


def explain(err: BaseException, part: str = "") -> str:
    """Turn a hardware exception into a short reason a person can act on."""
    text = str(err) or err.__class__.__name__
    low = text.lower()
    code = getattr(err, "errno", None)
    if code == EREMOTEIO or "remote i/o" in low or "no i2c device" in low:
        return "no answer on I2C: check the wiring and the address"
    if isinstance(err, FileNotFoundError) and "i2c" in low:
        return "I2C is turned off: enable it with sudo raspi-config"
    if "gpio busy" in low or code == errno.EBUSY or "device or resource busy" in low:
        return "in use by another program: is the garagecam service already running?"
    if isinstance(err, PermissionError) or code == errno.EACCES:
        return f"permission denied ({text})"
    if part == "camera" and isinstance(err, IndexError):
        return "no camera found: check the ribbon cable"
    if isinstance(err, ImportError):
        return f"software missing, run scripts/install.sh: {text}"
    return text
