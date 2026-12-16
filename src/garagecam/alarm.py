"""Alarm escalation: text everyone, sound the siren, and keep calling until someone
presses 1 on a call, replies OK to a text, or presses Acknowledge on the web page.

Also the remote siren: reply SIREN to a text or press Sound siren on the web page
(for example after a motion picture shows someone who shouldn't be there), and
reply OFF or press Stop siren to silence it. It still shuts off after SIREN_MAX_SEC.
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

PICTURE_TIMEOUT_SEC = 15  # an alarm text waits at most this long for its picture


def run_with_deadline(fn, timeout: float, what: str):
    """fn() on a helper thread; its result, or None if it fails or takes longer
    than timeout seconds (a hung camera then can't hold up a text)."""
    box: list = []

    def run():
        try:
            box.append(fn())
        except Exception:
            log.exception("%s failed", what)

    t = threading.Thread(target=run, name=what, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        log.error("%s took longer than %g s; going on without it", what, timeout)
        return None
    return box[0] if box else None


@dataclass
class AlarmState:
    id: str
    reason: str
    message: str
    started: float
    acknowledged_by: str | None = None
    acknowledged_at: float | None = None
    call_rounds: int = 0
    siren_off_ok: bool | None = None  # did the relay take OFF when this alarm was acknowledged
    history: list[str] = field(default_factory=list)
    level: int = 3  # alert level for this alarm's messages: 1 text, 2 email, 3 both, 0 none


class AlarmManager:
    def __init__(self, cfg, notifier, siren, events_log=None):
        self.cfg = cfg
        self.notifier = notifier
        self.siren = siren
        self.events_log = events_log or (lambda *a, **k: None)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self.current: AlarmState | None = None
        self.last: AlarmState | None = None

    @property
    def active(self) -> bool:
        return self.current is not None and self.current.acknowledged_at is None

    def trigger(self, reason: str, message: str, picture=None, level: int = 3) -> AlarmState:
        """Start the alarm. The siren turns on right away; the text (with a picture,
        if one can be taken) and the calls run in the background, so a slow camera
        or Twilio never holds up the siren. picture is a Path, or a function that
        takes one and returns a Path or None. level (TEMP_ALERT_LEVEL) says whether
        this alarm's messages go by text, email, both or neither; it doesn't touch
        the siren or the calls, which have their own switches."""
        with self._lock:
            if self.active:
                # Already escalating: just tell everyone what changed.
                self.current.history.append(message)
                state, new = self.current, False
            else:
                state = AlarmState(secrets.token_urlsafe(8), reason, message, time.time(), level=level)
                self.current, new = state, True
                # Under the lock, so an Acknowledge can't land between the alarm
                # starting and the siren turning on and leave the siren sounding.
                siren_ok = self.siren.on() if self.siren.enabled else None
        if not new:
            self._background(self._send_text, message + " Alarm still active.", picture, state.level)
            return state

        self.events_log("alarm", reason=reason, message=message, alarm_id=state.id)
        how = []
        if self.cfg.calls_enabled and self.cfg.call_numbers:
            how.append("press 1 on the call")
        if level & 1:  # texts go out, so a reply can silence it
            how.append("reply OK")
        else:  # email only: no text to reply to
            how.append("press Acknowledge on the live view page")
        body = f"{message} To silence: {' or '.join(how)}."
        if siren_ok is False and getattr(self.siren, "state", "") == "uncertain":
            body += (" The siren relay is faulty (it didn't take an earlier OFF), so the siren "
                     "may or may not be sounding.")
        elif siren_ok is False:
            body += " The siren relay is not working, so the siren is NOT sounding."
        self._background(self._send_text, body, picture, level)
        if self.cfg.calls_enabled and self.cfg.call_numbers:
            self._wake.clear()
            self._background(self._call_loop, state, name="alarm-calls")
        return state

    @staticmethod
    def _background(target, *args, name: str = "alarm-text") -> None:
        threading.Thread(target=target, args=args, name=name, daemon=True).start()

    def _send_text(self, body: str, picture=None, level: int = 3) -> None:
        if not level:
            log.info("Alarm message not sent (alert level 0): %s", body)
            return
        if callable(picture):
            picture = run_with_deadline(picture, PICTURE_TIMEOUT_SEC, "alarm picture")
        try:
            self.notifier.alert(body, picture, level)
        except Exception:
            log.exception("Alarm text failed")

    def _call_loop(self, state: AlarmState) -> None:
        spoken = state.message.replace("°F", " degrees").replace("°", " degrees")
        while state.acknowledged_at is None and state.call_rounds < self.cfg.call_max_rounds:
            state.call_rounds += 1
            log.warning("Alarm %s: call round %d", state.id, state.call_rounds)
            # Ring every number at the same time so the fastest person can answer.
            for number in self.cfg.call_numbers:
                if state.acknowledged_at is not None:
                    return
                self.notifier.call(number, "Garage alarm. " + spoken, state.id)
            self._wake.wait(self.cfg.call_repeat_min * 60)
        if state.acknowledged_at is None:
            log.error("Alarm %s: gave up calling after %d rounds", state.id, state.call_rounds)
            self._send_text("Garage alarm calls have stopped after "
                            f"{state.call_rounds} rounds with no answer. Alarm is still unacknowledged.",
                            level=state.level)

    def acknowledge(self, by: str, alarm_id: str | None = None) -> bool:
        with self._lock:
            state = self.current
            if state is None or state.acknowledged_at is not None:
                return False
            if alarm_id and alarm_id != state.id:
                return False
            off_ok = self._ack_locked(state, by)
        self._wake.set()
        self.events_log("alarm_ack", alarm_id=state.id, by=by)
        self._send_text(f"Garage alarm acknowledged by {by}. {self._siren_off_words(off_ok)}, calls stopped.",
                        level=state.level)
        return True

    def _ack_locked(self, state: AlarmState, by: str) -> bool:
        """Mark the alarm acknowledged and turn the siren off, both under self._lock,
        so a new alarm can't start in between and then have its siren turned off."""
        state.acknowledged_by = by
        state.acknowledged_at = time.time()
        self.last, self.current = state, None
        state.siren_off_ok = bool(self.siren.off())
        return state.siren_off_ok

    @staticmethod
    def _siren_off_words(off_ok: bool) -> str:
        if off_ok:
            return "Siren off"
        return ("The siren relay did NOT take the OFF command, so the siren may still be "
                "sounding (retrying every few seconds)")

    def sound_siren(self, by: str) -> bool:
        """Turn the siren on by hand. Runs until silenced or SIREN_MAX_SEC passes."""
        if not self.siren.enabled:
            return False
        if not getattr(self.siren, "working", True):
            self.notifier.text(f"{by} asked for the garage siren, but the siren relay is not working.")
            return False
        if not self.siren.on():
            if getattr(self.siren, "state", "") == "uncertain":
                self.notifier.text(f"{by} asked for the garage siren, but the siren relay is faulty "
                                   "(it didn't take an earlier OFF), so it may or may not be sounding.")
            else:
                self.notifier.text(f"{by} asked for the garage siren, but the siren relay did not respond.")
            return False
        self.events_log("siren_remote", by=by)
        minutes = round(self.siren.max_sec / 60, 1)
        self.notifier.text(f"Garage siren turned ON by {by}. It stops by itself within "
                           f"{minutes:g} min. Reply OFF to stop it now.")
        return True

    def silence(self, by: str) -> str | None:
        """Stop whatever is sounding: acknowledges an active alarm (siren and calls),
        otherwise just turns off a siren started by hand. Returns what it did."""
        with self._lock:  # same lock as trigger(): a new alarm can't slip in between
            state = self.current
            if state is not None and state.acknowledged_at is None:
                what, off_ok = "alarm", self._ack_locked(state, by)
            elif self.siren.is_on:
                what, off_ok = "siren", self.siren.off()
            else:
                return None
        if what == "alarm":
            self._wake.set()
            self.events_log("alarm_ack", alarm_id=state.id, by=by)
            self._send_text(f"Garage alarm acknowledged by {by}. "
                            f"{self._siren_off_words(off_ok)}, calls stopped.", level=state.level)
        else:
            self.events_log("siren_off", by=by, relay_ok=off_ok)
            self.notifier.text(f"Garage siren turned off by {by}." if off_ok else
                               f"{by} asked to stop the garage siren. {self._siren_off_words(False)}.")
        return what

    def status(self) -> dict:
        s = self.current
        return {
            "active": self.active,
            "reason": s.reason if s else None,
            "message": s.message if s else None,
            "started": s.started if s else None,
            "call_rounds": s.call_rounds if s else 0,
            "siren_on": self.siren.is_on,
            "siren_state": getattr(self.siren, "state", "on" if self.siren.is_on else "off"),
            "last_ack_by": self.last.acknowledged_by if self.last else None,
        }
