"""Daily check retries, the heartbeat thread, and --daily-check results."""

import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import garagecam.app as app_mod
import garagecam.checks as checks_mod
from garagecam.app import GarageCam
from garagecam.web import create_app
from test_health import sim_cfg, wait_for

CHI = ZoneInfo("America/Chicago")
NOON = datetime(2026, 12, 13, 12, 0, 30, tzinfo=CHI)
TWO = "+16125551111,+16125552222"


def flaky_texts(gc, refuse):
    """Twilio stand-in that refuses the numbers in refuse (a set you can change)."""
    calls = []

    def text(body, picture=None, numbers=None, accepted=None, email=True):
        numbers = list(numbers if numbers is not None else gc.cfg.alert_numbers)
        calls.append(numbers)
        ok = [n for n in numbers if n not in refuse]
        if accepted is not None:
            accepted.extend(ok)
        return len(ok)

    gc.notifier.text = text
    return calls


def test_daily_retries_only_missing_numbers(tmp_path, monkeypatch):
    gc = GarageCam(sim_cfg(tmp_path, ALERT_PHONE_NUMBERS=TWO))
    refuse = {"+16125552222"}
    calls = flaky_texts(gc, refuse)
    clock = [1000.0]
    monkeypatch.setattr(app_mod.time, "time", lambda: clock[0])
    try:
        gc._daily_check_tick(NOON)
        assert calls == [["+16125551111", "+16125552222"]]
        gc._daily_check_tick(NOON)  # too soon to retry
        assert len(calls) == 1
        clock[0] += 600
        refuse.clear()
        gc._daily_check_tick(NOON)
        assert calls[-1] == ["+16125552222"]  # the first number isn't texted twice
        clock[0] += 600
        gc._daily_check_tick(NOON)
        assert len(calls) == 2  # everyone has it now
    finally:
        gc.stop()


def test_daily_gives_up_after_three_retries(tmp_path, monkeypatch):
    gc = GarageCam(sim_cfg(tmp_path))
    calls = flaky_texts(gc, {"+16125551111"})
    clock = [1000.0]
    monkeypatch.setattr(app_mod.time, "time", lambda: clock[0])
    try:
        for _ in range(10):
            gc._daily_check_tick(NOON)
            clock[0] += 600
        assert len(calls) == 4  # first try + 3 retries
    finally:
        gc.stop()


def test_daily_progress_survives_restart(tmp_path):
    gc = GarageCam(sim_cfg(tmp_path))
    flaky_texts(gc, set())
    gc._daily_check_tick(NOON)
    gc.stop()
    gc2 = GarageCam(sim_cfg(tmp_path))
    calls = flaky_texts(gc2, set())
    try:
        gc2._daily_check_tick(NOON)
        assert calls == []
    finally:
        gc2.stop()


def test_state_write_failure_doesnt_stop_heartbeat_or_repeat_texts(tmp_path, monkeypatch):
    beats = []
    monkeypatch.setattr(GarageCam, "_heartbeat", lambda self: beats.append(self.health.all_ok))
    gc = GarageCam(sim_cfg(tmp_path, HEALTHCHECK_URL="https://hc.example/x", HEALTHCHECK_INTERVAL_SEC="0.05",
                           DAILY_CHECK_TIME="0:00"))
    calls = flaky_texts(gc, set())

    def broken(**_):
        raise OSError(28, "No space left on device")

    gc.storage.save_state = broken
    gc.start()
    try:
        assert wait_for(lambda: len(beats) >= 3)
        assert wait_for(lambda: not gc.health.is_ok("storage"))
        assert wait_for(lambda: beats[-1] is False)  # heartbeat reports the problem
        assert len([c for c in calls if c]) <= 2  # daily check (+ health text), not repeated every 15 s
    finally:
        gc.stop()


def run_service(gc):
    from werkzeug.serving import make_server
    server = make_server("127.0.0.1", 0, create_app(gc))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_cli_reports_zero_accepted(tmp_path):
    gc = GarageCam(sim_cfg(tmp_path))
    flaky_texts(gc, {"+16125551111"})
    server = run_service(gc)
    try:
        lines = []
        cfg = sim_cfg(tmp_path, WEB_PORT=str(server.server_port))
        assert checks_mod.send_daily_check(cfg, out=lines.append) == 1
        assert "0 of 1" in lines[1] and "NOT accepted for +16125551111" in lines[1]
    finally:
        server.shutdown()
        gc.stop()


def test_cli_timeout_does_not_send_again(tmp_path, monkeypatch):
    import socket
    sent = []
    monkeypatch.setattr(checks_mod.Notifier, "text", lambda *a, **k: sent.append(1) or 1)

    def slow(*a, **k):
        raise socket.timeout("timed out")

    monkeypatch.setattr("urllib.request.urlopen", slow)
    lines = []
    assert checks_mod.send_daily_check(sim_cfg(tmp_path), out=lines.append) == 1
    assert "didn't answer in time" in lines[0] and not sent
