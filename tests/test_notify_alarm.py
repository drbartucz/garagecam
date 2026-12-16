import threading
import time
from types import SimpleNamespace

from garagecam.alarm import AlarmManager
from garagecam.notify import call_twiml, media_url, verify_media


def test_signed_media_roundtrip():
    url = media_url("https://x.example", "secret", "snapshots/2026-12-05/120000_daily.jpg", 1, now=1000)
    q = dict(p.split("=") for p in url.split("?")[1].split("&"))
    rel = "snapshots/2026-12-05/120000_daily.jpg"
    assert verify_media("secret", rel, q["e"], q["s"], now=1000)
    assert not verify_media("secret", rel, q["e"], q["s"], now=1000 + 3601)  # expired
    assert not verify_media("other", rel, q["e"], q["s"], now=1000)
    assert not verify_media("secret", "snapshots/other.jpg", q["e"], q["s"], now=1000)


def test_twiml_escapes():
    x = call_twiml("Temp > 150 & rising", "https://x/twilio/ack?alarm=a&b")
    assert "&gt; 150 &amp; rising" in x and "alarm=a&amp;b" in x and 'numDigits="1"' in x


class FakeNotifier:
    def __init__(self):
        self.texts, self.calls, self.emails = [], [], []

    def text(self, body, picture=None, numbers=None, accepted=None, email=True):
        self.texts.append(body)

    def alert(self, body, picture=None, level=3):
        if level & 1:
            self.texts.append(body)
        if level & 2:
            self.emails.append(body)

    def call(self, number, message, alarm_id):
        self.calls.append(number)


class FakeSiren:
    is_on = False
    enabled = True
    max_sec = 300.0

    def on(self, seconds=None):
        self.is_on = True
        return True

    def off(self):
        self.is_on = False
        return True


def wait_for(cond, sec=2.0):
    end = time.time() + sec
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def make(**over):
    cfg = SimpleNamespace(**{"calls_enabled": True, "call_numbers": ["+1", "+2"], "call_repeat_min": 0.001,
                             "call_max_rounds": 3, **over})
    n, s = FakeNotifier(), FakeSiren()
    return AlarmManager(cfg, n, s), n, s


def test_alarm_calls_until_rounds_run_out():
    am, n, s = make()
    am.trigger("high", "Hot")
    assert s.is_on
    assert wait_for(lambda: n.texts) and "press 1" in n.texts[0]
    for _ in range(100):
        if any("have stopped" in t for t in n.texts):
            break
        time.sleep(0.02)
    assert n.calls == ["+1", "+2"] * 3


def test_ack_stops_everything():
    am, n, s = make(call_max_rounds=1000)
    am.cfg.call_repeat_min = 1  # long wait so ack interrupts it
    st = am.trigger("high", "Hot")
    time.sleep(0.05)
    assert not am.acknowledge("+1", alarm_id="wrong")
    assert am.acknowledge("+1", alarm_id=st.id)
    assert not s.is_on and not am.active and "acknowledged by +1" in n.texts[-1]
    time.sleep(0.05)
    assert len(n.calls) == 2
    assert not am.acknowledge("+1")  # second ack is a no-op


def test_second_trigger_only_texts():
    am, n, s = make(call_max_rounds=1)
    am.trigger("rapid_rise", "Rising")
    am.trigger("high", "Hot")
    assert wait_for(lambda: any("still active" in t for t in n.texts))


def test_remote_siren_on_and_off():
    am, n, s = make()
    assert am.silence("+1") is None  # nothing sounding
    assert am.sound_siren("+1")
    assert s.is_on and not am.active and not n.calls
    assert "ON by +1" in n.texts[-1] and "5 min" in n.texts[-1]
    assert am.silence("+2") == "siren"
    assert not s.is_on and "off by +2" in n.texts[-1]


def test_silence_during_alarm_acknowledges_it():
    am, n, s = make(call_max_rounds=1000)
    am.cfg.call_repeat_min = 1
    am.trigger("high", "Hot")
    am.sound_siren("+1")
    assert am.silence("+1") == "alarm"
    assert not am.active and not s.is_on and "acknowledged by +1" in n.texts[-1]


def test_siren_disabled():
    am, n, s = make()
    s.enabled = False
    assert not am.sound_siren("+1") and not n.texts


class BlockingNotifier(FakeNotifier):
    """Texts hang until released, like Twilio with a dead internet link."""

    def __init__(self):
        super().__init__()
        self.release = threading.Event()

    def text(self, body, picture=None, numbers=None, accepted=None, email=True):
        if "acknowledged" not in body:
            self.release.wait(5)
        super().text(body, picture, numbers, accepted)


def test_siren_starts_before_a_stuck_text_and_picture():
    from garagecam.gpio import Siren
    cfg = SimpleNamespace(calls_enabled=True, call_numbers=["+1"], call_repeat_min=0.001, call_max_rounds=1)
    n, siren = BlockingNotifier(), Siren(True, 27, True, 60, simulate=True)
    am = AlarmManager(cfg, n, siren)
    camera_release = threading.Event()
    t0 = time.time()
    am.trigger("high", "Hot", lambda: camera_release.wait(5) and None)
    assert siren.is_on and time.time() - t0 < 0.5  # neither camera nor Twilio held it up
    assert wait_for(lambda: n.calls == ["+1"])  # calls don't wait for the text either
    camera_release.set()
    n.release.set()
    am.acknowledge("+1")
    siren.close()


def test_ack_during_stuck_text_keeps_siren_off():
    from garagecam.gpio import Siren
    cfg = SimpleNamespace(calls_enabled=True, call_numbers=["+1"], call_repeat_min=0.05, call_max_rounds=1000)
    n, siren = BlockingNotifier(), Siren(True, 27, True, 60, simulate=True)
    am = AlarmManager(cfg, n, siren)
    am.trigger("high", "Hot")
    assert wait_for(lambda: n.calls)
    assert am.acknowledge("web")
    n.release.set()  # the stuck alarm text finally goes out
    time.sleep(0.3)
    assert not siren.is_on and not am.active
    rounds = len(n.calls)
    time.sleep(0.2)
    assert len(n.calls) == rounds  # no new call rounds after the ack


def test_relay_failure_still_texts_and_calls():
    am, n, s = make(call_max_rounds=1)
    s.on = lambda seconds=None: False
    am.trigger("high", "Hot")
    assert wait_for(lambda: n.texts and n.calls)
    assert "NOT sounding" in n.texts[0]


def test_siren_deadline_not_extended_by_repeats():
    from garagecam.gpio import Siren
    s = Siren(True, 27, True, 0.4, simulate=True)
    assert s.on()
    time.sleep(0.25)
    assert s.on()  # a second SIREN reply near the end
    time.sleep(0.25)
    assert not s.is_on  # still stopped at the first run's cap


def test_siren_test_refused_while_sounding():
    from garagecam.gpio import Siren
    s = Siren(True, 27, True, 0.5, simulate=True)
    assert s.on()
    assert not s.test(3)
    time.sleep(0.7)
    assert not s.is_on


def test_alarm_during_test_beep_gets_full_time():
    from garagecam.gpio import Siren
    s = Siren(True, 27, True, 0.6, simulate=True)
    assert s.test(0.1) and s.on()
    time.sleep(0.3)
    assert s.is_on
    assert wait_for(lambda: not s.is_on, 1.0)


def test_relay_error_reported():
    from garagecam.gpio import Siren

    class BadRelay:
        def on(self):
            raise OSError("GPIO busy")

        def off(self):
            pass

    s = Siren(True, 27, True, 5, simulate=True)
    s._dev = BadRelay()
    results = []
    s.on_result = lambda ok, err, command: results.append(ok)
    assert not s.on() and not s.is_on and results == [False]


class PausableRelay:
    """Relay stand-in whose OFF can be held (pause) or refused (refuse_off)."""

    def __init__(self):
        self.powered = False
        self.refuse_off = False
        self.pause = threading.Event()
        self.pause.set()
        self.in_off = threading.Event()

    def on(self):
        self.powered = True

    def off(self):
        self.in_off.set()
        self.pause.wait(5)
        if self.refuse_off:
            raise OSError("relay stuck")
        self.powered = False

    def close(self):
        pass


def relay_siren(max_sec=60):
    from garagecam.gpio import Siren
    s = Siren(True, 27, True, max_sec, simulate=True)
    s._dev = PausableRelay()
    return s


def test_ack_cant_silence_a_newer_alarm():
    cfg = SimpleNamespace(calls_enabled=False, call_numbers=[], call_repeat_min=1, call_max_rounds=1)
    siren, n = relay_siren(), FakeNotifier()
    am = AlarmManager(cfg, n, siren)
    am.trigger("high", "Hot")
    siren._dev.pause.clear()  # hold the OFF command
    ack = threading.Thread(target=am.acknowledge, args=("web",))
    ack.start()
    assert siren._dev.in_off.wait(2)
    second = threading.Thread(target=am.trigger, args=("rapid_rise", "Rising fast"))
    second.start()  # waits for the acknowledge to finish
    time.sleep(0.1)
    siren._dev.pause.set()
    ack.join(2)
    second.join(2)
    assert am.active and am.current.reason == "rapid_rise"
    assert siren.is_on and siren._dev.powered  # the new alarm's siren is sounding
    siren.close()


def test_refused_off_is_reported_and_retried(monkeypatch):
    import garagecam.gpio as gpio_mod
    monkeypatch.setattr(gpio_mod, "OFF_RETRY_SEC", 0.05)
    cfg = SimpleNamespace(calls_enabled=False, call_numbers=[], call_repeat_min=1, call_max_rounds=1)
    siren, n = relay_siren(), FakeNotifier()
    results = []
    siren.on_result = lambda ok, err, command: results.append((ok, command))
    am = AlarmManager(cfg, n, siren)
    am.trigger("high", "Hot")
    siren._dev.refuse_off = True
    assert am.acknowledge("web")
    assert "did NOT take the OFF command" in n.texts[-1]
    assert siren.state == "uncertain" and siren.is_on and siren._dev.powered
    assert am.status()["siren_state"] == "uncertain"
    assert (False, "off") in results
    assert not siren.test(3)  # no test beep while it may be sounding
    siren._dev.refuse_off = False  # the relay recovers: the retry turns it off
    assert wait_for(lambda: siren.state == "off" and not siren._dev.powered)
    assert results[-1] == (True, "off")


def test_alarm_text_doesnt_wait_forever_for_a_picture(monkeypatch):
    import garagecam.alarm as alarm_mod
    monkeypatch.setattr(alarm_mod, "PICTURE_TIMEOUT_SEC", 0.2)
    am, n, s = make(calls_enabled=False)
    stuck = threading.Event()
    am.trigger("high", "Hot", lambda: stuck.wait(10))  # camera hangs
    assert wait_for(lambda: n.texts, 2.0)  # sent without the picture
    stuck.set()


def test_on_during_failed_off_keeps_retrying_and_first_deadline(monkeypatch):
    import garagecam.gpio as gpio_mod
    monkeypatch.setattr(gpio_mod, "OFF_RETRY_SEC", 0.05)
    siren = relay_siren(max_sec=0.3)
    relay = siren._dev
    assert siren.on()
    relay.refuse_off = True
    assert wait_for(lambda: siren.state == "uncertain")  # OFF at the deadline was refused
    t_fail = time.monotonic()
    assert not siren.on()  # another SIREN reply / alarm: refused, timers untouched
    assert not siren.on(60)
    assert siren.state == "uncertain" and siren._timer is not None
    time.sleep(0.12)
    relay.refuse_off = False  # relay recovers: the next OFF retry takes it
    assert wait_for(lambda: siren.state == "off" and not relay.powered, 1.0)
    assert time.monotonic() - t_fail < 0.5  # not pushed out to a new run
    assert siren.on() and siren.is_on  # a fresh run works once OFF went through
    siren.off()


def test_alarm_text_when_relay_is_stuck_after_failed_off(monkeypatch):
    import garagecam.gpio as gpio_mod
    monkeypatch.setattr(gpio_mod, "OFF_RETRY_SEC", 10)
    cfg = SimpleNamespace(calls_enabled=False, call_numbers=[], call_repeat_min=1, call_max_rounds=1)
    siren, n = relay_siren(), FakeNotifier()
    am = AlarmManager(cfg, n, siren)
    am.trigger("high", "Hot")
    siren._dev.refuse_off = True
    am.acknowledge("web")
    am.trigger("high", "Hot again")
    assert wait_for(lambda: any("may or may not be sounding" in t for t in n.texts))
    siren._dev.refuse_off = False
    siren.close()
