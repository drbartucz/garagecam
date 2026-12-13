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


@dataclass
class AlarmState:
    id: str
    reason: str
    message: str
    started: float
    acknowledged_by: str | None = None
    acknowledged_at: float | None = None
    call_rounds: int = 0
    history: list[str] = field(default_factory=list)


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

    def trigger(self, reason: str, message: str, picture: Path | None = None) -> AlarmState:
        with self._lock:
            if self.active:
                # Already escalating: just tell everyone what changed.
                self.current.history.append(message)
                state, new = self.current, False
            else:
                state = AlarmState(secrets.token_urlsafe(8), reason, message, time.time())
                self.current, new = state, True
        if not new:
            self.notifier.text(message + " Alarm still active.", picture)
            return state

        self.events_log("alarm", reason=reason, message=message, alarm_id=state.id)
        how = []
        if self.cfg.calls_enabled and self.cfg.call_numbers:
            how.append("press 1 on the call")
        how.append("reply OK")
        self.notifier.text(f"{message} To silence: {' or '.join(how)}.", picture)
        self.siren.on()
        if self.cfg.calls_enabled and self.cfg.call_numbers:
            self._wake.clear()
            threading.Thread(target=self._call_loop, args=(state,), name="alarm-calls", daemon=True).start()
        return state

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
            self.notifier.text("Garage alarm calls have stopped after "
                               f"{state.call_rounds} rounds with no answer. Alarm is still unacknowledged.")

    def acknowledge(self, by: str, alarm_id: str | None = None) -> bool:
        with self._lock:
            state = self.current
            if state is None or state.acknowledged_at is not None:
                return False
            if alarm_id and alarm_id != state.id:
                return False
            state.acknowledged_by = by
            state.acknowledged_at = time.time()
            self.last, self.current = state, None
        self._wake.set()
        self.siren.off()
        self.events_log("alarm_ack", alarm_id=state.id, by=by)
        self.notifier.text(f"Garage alarm acknowledged by {by}. Siren off, calls stopped.")
        return True

    def sound_siren(self, by: str) -> bool:
        """Turn the siren on by hand. Runs until silenced or SIREN_MAX_SEC passes."""
        if not self.siren.enabled:
            return False
        if not getattr(self.siren, "working", True):
            self.notifier.text(f"{by} asked for the garage siren, but the siren relay is not working.")
            return False
        self.siren.on()
        self.events_log("siren_remote", by=by)
        minutes = round(self.siren.max_sec / 60, 1)
        self.notifier.text(f"Garage siren turned ON by {by}. It stops by itself after "
                           f"{minutes:g} min. Reply OFF to stop it now.")
        return True

    def silence(self, by: str) -> str | None:
        """Stop whatever is sounding: acknowledges an active alarm (siren and calls),
        otherwise just turns off a siren started by hand. Returns what it did."""
        if self.active:
            return "alarm" if self.acknowledge(by) else None
        if self.siren.is_on:
            self.siren.off()
            self.events_log("siren_off", by=by)
            self.notifier.text(f"Garage siren turned off by {by}.")
            return "siren"
        return None

    def status(self) -> dict:
        s = self.current
        return {
            "active": self.active,
            "reason": s.reason if s else None,
            "message": s.message if s else None,
            "started": s.started if s else None,
            "call_rounds": s.call_rounds if s else 0,
            "siren_on": self.siren.is_on,
            "last_ack_by": self.last.acknowledged_by if self.last else None,
        }
