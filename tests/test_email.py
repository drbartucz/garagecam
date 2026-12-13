import time
from types import SimpleNamespace

import pytest

from garagecam import mailer as mailer_mod
from garagecam.config import Config, ConfigError
from garagecam.mailer import Mailer, build_message, subject_for
from garagecam.notify import Notifier, media_url

EMAIL_ENV = {"SMTP_HOST": "smtp.protonmail.ch", "SMTP_USER": "garagecam@example.com",
             "SMTP_PASSWORD": "token", "ALERT_EMAILS": "a@example.com; b@example.com, A@example.com"}


def sim_cfg(tmp_path, **extra):
    env = {"SIMULATE": "true", "DATA_DIR": str(tmp_path), "ALERT_PHONE_NUMBERS": "+16125551111",
           "PUBLIC_BASE_URL": "https://garagecam.example", "MEDIA_SIGNING_SECRET": "s",
           "HEALTHCHECK_URL": "", **EMAIL_ENV, **extra}
    return Config.from_env(env)


# ------------------------------------------------------------------ settings

def test_email_settings(tmp_path):
    cfg = sim_cfg(tmp_path)
    assert cfg.alert_emails == ["a@example.com", "b@example.com"]  # duplicate dropped
    assert (cfg.smtp_port, cfg.smtp_security) == (587, "starttls")
    assert sim_cfg(tmp_path, SMTP_PORT="465").smtp_security == "ssl"
    off = Config.from_env({"SIMULATE": "true"})
    assert not Mailer(off).enabled


@pytest.mark.parametrize("key,value", [("ALERT_EMAILS", "not-an-address"), ("SMTP_PASSWORD", ""),
                                       ("SMTP_SECURITY", "tls1"), ("SMTP_PORT", "70000"),
                                       ("EMAIL_MAX_ATTACH_MB", "-1")])
def test_bad_email_settings(tmp_path, key, value):
    with pytest.raises(ConfigError):
        sim_cfg(tmp_path, **{key: value})


# ------------------------------------------------------------------ message

def test_subject():
    assert subject_for("Garage alarm! 151°F. Siren on.") == "Garage alarm! 151°F"
    assert subject_for("Motion at 3 PM. Clip saved.").startswith("Garage cam: Motion")
    assert len(subject_for("Garage " + "x" * 200)) <= 70


def test_build_message_attaches_small_picture(tmp_path):
    pic = tmp_path / "p.jpg"
    pic.write_bytes(b"\xff\xd8" + b"x" * 1000)
    msg = build_message("g@example.com", ["a@example.com"], "Garage motion at 3 PM.", pic,
                        [("Picture", "https://x/m/p"), ("Clip", None)], max_attach_bytes=10_000)
    parts = list(msg.iter_attachments())
    assert len(parts) == 1 and parts[0].get_filename() == "p.jpg"
    body = msg.get_body(("plain",)).get_content()
    assert "Picture: https://x/m/p" in body and "Clip" not in body and "Replies to this email" in body


def test_build_message_skips_big_picture(tmp_path):
    pic = tmp_path / "p.jpg"
    pic.write_bytes(b"x" * 5000)
    msg = build_message("g@example.com", ["a@example.com"], "Garage test.", pic, None, max_attach_bytes=1000)
    assert not list(msg.iter_attachments())
    assert "not attached" in msg.get_body(("plain",)).get_content()


# ------------------------------------------------------------------ sending

class FakeSMTP:
    instances = []
    fail_login = False

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port, self.calls, self.sent = host, port, [], []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.calls.append("quit")

    def starttls(self, context=None):
        self.calls.append("starttls")

    def login(self, user, password):
        self.calls.append(("login", user, password))
        if FakeSMTP.fail_login:
            raise OSError("535 authentication failed")

    def send_message(self, msg):
        self.sent.append(msg)

    def noop(self):
        self.calls.append("noop")

    def close(self):
        self.calls.append("close")


@pytest.fixture
def fake_smtp(monkeypatch):
    FakeSMTP.instances, FakeSMTP.fail_login = [], False
    monkeypatch.setattr(mailer_mod.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(mailer_mod.smtplib, "SMTP_SSL", FakeSMTP)
    return FakeSMTP


def test_mailer_sends_with_starttls(tmp_path, fake_smtp):
    cfg = sim_cfg(tmp_path, DRY_RUN="false", TWILIO_ACCOUNT_SID="AC1", TWILIO_AUTH_TOKEN="t",
                  TWILIO_FROM_NUMBER="+16125550000")
    results = []
    m = Mailer(cfg)
    m.on_result = lambda ok, err: results.append(ok)
    assert m.send("Garage test.", links=[("Live view", "https://x")])
    s = fake_smtp.instances[0]
    assert (s.host, s.port) == ("smtp.protonmail.ch", 587)
    assert s.calls[:2] == ["starttls", ("login", "garagecam@example.com", "token")]
    assert s.sent[0]["To"] == "a@example.com, b@example.com" and results == [True]


def test_mailer_failure_reports_and_does_not_raise(tmp_path, fake_smtp):
    cfg = sim_cfg(tmp_path, DRY_RUN="false", TWILIO_ACCOUNT_SID="AC1", TWILIO_AUTH_TOKEN="t",
                  TWILIO_FROM_NUMBER="+16125550000")
    fake_smtp.fail_login = True
    results = []
    m = Mailer(cfg)
    m.on_result = lambda ok, err: results.append((ok, str(err)))
    assert not m.send("Garage test.")
    assert results == [(False, "535 authentication failed")]
    assert "close" in fake_smtp.instances[0].calls
    with pytest.raises(OSError):
        m.login_check()


def test_every_text_is_emailed(tmp_path, monkeypatch):
    cfg = sim_cfg(tmp_path)
    n = Notifier(cfg, tmp_path)
    sent = []
    monkeypatch.setattr(n.mailer, "send", lambda body, picture=None, links=None, to=None: sent.append((body, links)) or True)
    pic = tmp_path / "snapshots" / "d" / "p.jpg"
    pic.parent.mkdir(parents=True)
    pic.write_bytes(b"x")
    n.text("Garage alarm.", pic)
    n.text("Reply only.", numbers=["+16125551111"], email=False)
    assert len(sent) == 1 and sent[0][0] == "Garage alarm."
    labels = [label for label, _ in sent[0][1]]
    assert labels == ["Picture", "Live view"]


def test_email_still_sent_when_texts_crash(tmp_path, monkeypatch):
    cfg = sim_cfg(tmp_path)
    n = Notifier(cfg, tmp_path)
    sent = []
    monkeypatch.setattr(n.mailer, "send", lambda *a, **k: sent.append(a) or True)

    def boom(*a):
        raise RuntimeError("twilio down")
    monkeypatch.setattr(n, "_send_texts", boom)
    with pytest.raises(RuntimeError):
        n.text("Garage alarm.")
    assert len(sent) == 1


# ------------------------------------------------------------------ app

def make_gc(tmp_path, **extra):
    pytest.importorskip("numpy")
    from garagecam.app import GarageCam
    return GarageCam(sim_cfg(tmp_path, **extra))


def test_email_part_health(tmp_path):
    gc = make_gc(tmp_path)
    assert "email" in gc.health.parts
    gc.notifier.mailer.on_result(False, OSError("connection refused"))
    assert not gc.health.is_ok("email")
    assert "Email" in gc.health.pending_text(str)
    gc.notifier.mailer.on_result(True, None)
    assert gc.health.is_ok("email")


def test_no_email_part_when_off(tmp_path):
    pytest.importorskip("numpy")
    from garagecam.app import GarageCam
    cfg = Config.from_env({"SIMULATE": "true", "DATA_DIR": str(tmp_path), "ALERT_PHONE_NUMBERS": "+16125551111"})
    assert "email" not in GarageCam(cfg).health.parts


def test_clip_link_emailed_when_alert_clip_ends(tmp_path, monkeypatch):
    gc = make_gc(tmp_path, MOTION_TEXT_COOLDOWN_MIN="10")
    emails, texts = [], []
    monkeypatch.setattr(gc.notifier, "email", lambda body, picture=None, links=None: emails.append((body, links)))
    monkeypatch.setattr(gc.notifier, "text", lambda *a, **k: texts.append(a))
    monkeypatch.setattr(gc, "snapshot", lambda kind: None)

    clip = gc.storage.clip_path()
    gc.motion_active = True
    gc._on_motion_start(clip)
    clip.parent.mkdir(parents=True, exist_ok=True)
    clip.write_bytes(b"video")
    gc._end_clip()
    assert wait_for(lambda: emails)
    body, links = emails[0]
    assert "clip" in body and links[0][0] == "Clip" and "/m/clips/" in links[0][1]

    # A second clip inside the text cooldown gets no text and no clip email.
    clip2 = tmp_path / "clips" / "x" / "second.mp4"
    clip2.parent.mkdir(parents=True)
    clip2.write_bytes(b"video")
    gc.motion_active = True
    gc._on_motion_start(clip2)
    gc._end_clip()
    time.sleep(0.2)
    assert len(emails) == 1 and len(texts) == 1


def test_clip_email_skipped_without_file(tmp_path, monkeypatch):
    gc = make_gc(tmp_path)
    emails = []
    monkeypatch.setattr(gc.notifier, "email", lambda *a, **k: emails.append(a))
    monkeypatch.setattr(gc.notifier, "text", lambda *a, **k: None)
    monkeypatch.setattr(gc, "snapshot", lambda kind: None)
    gc._on_motion_start(gc.storage.clip_path())  # e.g. PIR only, camera down: no file
    gc._end_clip()
    time.sleep(0.2)
    assert emails == []


def daily_fakes(gc, monkeypatch, accept):
    texts, emails = [], []

    def text(body, picture=None, numbers=None, accepted=None, email=True):
        texts.append(email)
        if accept and accepted is not None:
            accepted.extend(numbers)
    monkeypatch.setattr(gc.notifier, "text", text)
    monkeypatch.setattr(gc.notifier, "email", lambda body, picture=None, links=None: emails.append(body))
    monkeypatch.setattr(gc, "snapshot", lambda kind: None)
    return texts, emails


def test_daily_not_emailed_when_text_accepted(tmp_path, monkeypatch):
    gc = make_gc(tmp_path)
    texts, emails = daily_fakes(gc, monkeypatch, accept=True)
    assert gc.send_daily_check() == ["+16125551111"]
    assert texts == [False] and emails == []


def test_daily_emailed_once_when_text_refused(tmp_path, monkeypatch):
    gc = make_gc(tmp_path)
    texts, emails = daily_fakes(gc, monkeypatch, accept=False)
    assert gc.send_daily_check() == []
    assert len(emails) == 1 and "Garage daily check" in emails[0] and "not accepted for 1 of 1" in emails[0]
    gc.send_daily_check(["+16125551111"], email_on_fail=False)  # a retry
    assert len(emails) == 1 and texts == [False, False]


def test_test_text_sends_no_email(tmp_path, monkeypatch):
    from garagecam import checks
    cfg = sim_cfg(tmp_path)
    monkeypatch.setattr(checks, "_test_picture", lambda cfg, out: (None, ""))
    sent = []
    monkeypatch.setattr(Mailer, "send", lambda self, *a, **k: sent.append(a) or True)
    lines = []
    assert checks.send_test_text(cfg, out=lines.append) == 0
    assert sent == [] and not any("Email" in line for line in lines)


def test_test_email_sends_no_text(tmp_path, monkeypatch):
    from garagecam import checks
    cfg = sim_cfg(tmp_path)
    pic = tmp_path / "snapshots" / "d" / "t.jpg"
    pic.parent.mkdir(parents=True)
    pic.write_bytes(b"x")
    monkeypatch.setattr(checks, "_test_picture", lambda cfg, out: (pic, ""))
    texts = []
    monkeypatch.setattr(Notifier, "_send_texts", lambda self, *a: texts.append(a) or 1)
    lines = []
    assert checks.send_test_email(cfg, out=lines.append) == 0
    assert texts == [] and lines == ["Email sent to a@example.com, b@example.com."]


def test_test_email_when_email_off(tmp_path):
    from garagecam import checks
    cfg = Config.from_env({"SIMULATE": "true", "DATA_DIR": str(tmp_path)})
    lines = []
    assert checks.send_test_email(cfg, out=lines.append) == 1
    assert "Email is off" in lines[0]


def test_signed_clip_link_served(tmp_path):
    gc = make_gc(tmp_path)
    from garagecam.web import create_app
    clip = tmp_path / "clips" / "2026-12-13" / "120000_motion.mp4"
    clip.parent.mkdir(parents=True)
    clip.write_bytes(b"video")
    client = create_app(gc).test_client()
    url = media_url("https://garagecam.example", "s", "clips/2026-12-13/120000_motion.mp4", 1)
    assert client.get(url.replace("https://garagecam.example", "")).data == b"video"
    assert client.get("/m/clips/2026-12-13/120000_motion.mp4?e=1&s=bad").status_code == 404
    assert client.get("/m/state.json?" + url.split("?")[1]).status_code == 404


def wait_for(cond, sec=2.0):
    end = time.time() + sec
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()
