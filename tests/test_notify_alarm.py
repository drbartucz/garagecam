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
        self.texts, self.calls = [], []

    def text(self, body, picture=None, numbers=None):
        self.texts.append(body)

    def call(self, number, message, alarm_id):
        self.calls.append(number)


class FakeSiren:
    is_on = False

    def on(self, seconds=None):
        self.is_on = True

    def off(self):
        self.is_on = False


def make(**over):
    cfg = SimpleNamespace(**{"calls_enabled": True, "call_numbers": ["+1", "+2"], "call_repeat_min": 0.001,
                             "call_max_rounds": 3, **over})
    n, s = FakeNotifier(), FakeSiren()
    return AlarmManager(cfg, n, s), n, s


def test_alarm_calls_until_rounds_run_out():
    am, n, s = make()
    am.trigger("high", "Hot")
    assert s.is_on and "press 1" in n.texts[0]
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
    assert "still active" in n.texts[-1]
