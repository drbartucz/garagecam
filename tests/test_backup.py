"""Off-site backup to Cloudflare R2: signing, which files go, retries, app wiring."""

import hashlib
import os
import time
from datetime import datetime, timezone

import pytest

from garagecam import backup as backup_mod
from garagecam.backup import Backup, R2Client, UploadError, sign
from garagecam.config import Config, ConfigError

R2_ENV = {"R2_ACCOUNT_ID": "c8f86935033aa409f1975aff08414036", "R2_ACCESS_KEY_ID": "AKID",
          "R2_SECRET_ACCESS_KEY": "SECRET"}


# ------------------------------------------------------------------ signing


def test_sign_matches_aws_documented_example():
    # "Example: PUT Object" from the AWS S3 Signature Version 4 docs
    h = sign("PUT", "examplebucket.s3.amazonaws.com", "/test%24file.text",
             {"Date": "Fri, 24 May 2013 00:00:00 GMT", "x-amz-storage-class": "REDUCED_REDUNDANCY"},
             hashlib.sha256(b"Welcome to Amazon S3.").hexdigest(),
             "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
             datetime(2013, 5, 24, tzinfo=timezone.utc), region="us-east-1")
    assert h["Authorization"].endswith(
        "Signature=98ad721746da40c64f1a55b78f14c238d841ea1380cd77a1b5971af0ece108bd")
    assert "SignedHeaders=date;host;x-amz-content-sha256;x-amz-date;x-amz-storage-class" in h["Authorization"]


def test_sign_r2_put_matches_botocore():
    # Expected value computed once with botocore's S3SigV4Auth (region auto)
    body = b"hello garage"
    h = sign("PUT", "c8f86935033aa409f1975aff08414036.r2.cloudflarestorage.com",
             "/garagecam/clips/2026-12-16/101500_motion%20x.mp4",
             {"Content-Type": "video/mp4", "Content-Length": str(len(body))},
             hashlib.sha256(body).hexdigest(), "AKID", "SECRET",
             datetime(2026, 12, 16, 16, 30, 5, tzinfo=timezone.utc))
    assert h["Authorization"] == (
        "AWS4-HMAC-SHA256 Credential=AKID/20261216/auto/s3/aws4_request, "
        "SignedHeaders=content-length;content-type;host;x-amz-content-sha256;x-amz-date, "
        "Signature=513cb9f4d85a3a8b05856f21e19eb649a3ae59010d8f186a30b57cf153e24c2c")
    assert h["X-Amz-Date"] == "20261216T163005Z"


class FakeConn:
    calls = []
    status = 200
    reply = b""

    def __init__(self, host, timeout=None):
        self.host = host

    def request(self, method, path, body=None, headers=None):
        data = body.read() if hasattr(body, "read") else body
        FakeConn.calls.append((self.host, method, path, data, headers))

    def getresponse(self):
        conn = self

        class R:
            status = FakeConn.status

            def read(self, n=-1):
                return FakeConn.reply
        return R()

    def close(self):
        pass


def test_client_puts_file(tmp_path, monkeypatch):
    monkeypatch.setattr(backup_mod.http.client, "HTTPSConnection", FakeConn)
    FakeConn.calls, FakeConn.status = [], 200
    f = tmp_path / "a b.jpg"
    f.write_bytes(b"jpegdata")
    c = R2Client("acct", "garagecam", "AKID", "SECRET")
    assert c.put_file("snapshots/2026-12-16/a b.jpg", f, "image/jpeg") == 8
    host, method, path, data, headers = FakeConn.calls[0]
    assert host == "acct.r2.cloudflarestorage.com" and method == "PUT"
    assert path == "/garagecam/snapshots/2026-12-16/a%20b.jpg" and data == b"jpegdata"
    assert headers["X-Amz-Content-Sha256"] == hashlib.sha256(b"jpegdata").hexdigest()
    assert headers["Content-Type"] == "image/jpeg" and headers["Content-Length"] == "8"


def test_client_reports_refusal(tmp_path, monkeypatch):
    monkeypatch.setattr(backup_mod.http.client, "HTTPSConnection", FakeConn)
    FakeConn.status = 403
    FakeConn.reply = b"<Error><Code>AccessDenied</Code><Message>Access Denied</Message></Error>"
    f = tmp_path / "x.jpg"
    f.write_bytes(b"x")
    with pytest.raises(UploadError, match="HTTP 403 AccessDenied: Access Denied"):
        R2Client("acct", "garagecam", "k", "s").put_file("x.jpg", f, "image/jpeg")
    FakeConn.status, FakeConn.reply = 200, b""


# ------------------------------------------------------------------ choosing and uploading files


class FakeClient:
    def __init__(self):
        self.sent = []
        self.fail = None

    def put_file(self, key, path, content_type):
        if self.fail:
            raise UploadError(self.fail)
        self.sent.append((key, content_type))
        return path.stat().st_size


def put(root, rel, data=b"data", age=60.0):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    t = time.time() - age
    os.utime(p, (t, t))
    return p


def test_picks_finished_clips_and_pictures_newest_first(tmp_path):
    put(tmp_path, "clips/2026-12-15/100000_motion.mp4", age=3600)
    put(tmp_path, "snapshots/2026-12-16/110000_motion.jpg", age=120)
    put(tmp_path, "clips/2026-12-16/120000_motion.mp4", age=5)  # still being written
    put(tmp_path, "clips/2026-12-16/090000_motion_rest.mp4", age=120)  # about to be joined
    put(tmp_path, "clips/2026-12-16/080000_motion.joining.mp4", age=120)
    put(tmp_path, "clips/2026-12-16/070000_motion.mp4", b"", age=120)  # empty
    put(tmp_path, "temps/2026-12-16.csv", age=120)  # not backed up
    put(tmp_path, "state.json", age=120)
    c = FakeClient()
    b = Backup(tmp_path, c)
    assert b.run_once() == 2
    assert c.sent == [("snapshots/2026-12-16/110000_motion.jpg", "image/jpeg"),
                      ("clips/2026-12-15/100000_motion.mp4", "video/mp4")]


def test_left_over_rest_part_goes_after_ten_minutes(tmp_path):
    put(tmp_path, "clips/2026-12-16/090000_motion_rest.mp4", age=700)
    c = FakeClient()
    Backup(tmp_path, c).run_once()
    assert c.sent == [("clips/2026-12-16/090000_motion_rest.mp4", "video/mp4")]


def test_done_files_go_first_and_right_away(tmp_path):
    put(tmp_path, "clips/2026-12-15/100000_motion.mp4", age=3600)
    first = put(tmp_path, "clips/2026-12-16/120000_motion_first.mp4", age=0)
    c = FakeClient()
    b = Backup(tmp_path, c)
    b.done(first)
    b.run_once()
    assert [k for k, _ in c.sent] == ["clips/2026-12-16/120000_motion_first.mp4",
                                      "clips/2026-12-15/100000_motion.mp4"]


def test_clip_being_recorded_is_never_sent(tmp_path):
    rec = put(tmp_path, "clips/2026-12-16/120000_motion.mp4", age=600)
    c = FakeClient()
    b = Backup(tmp_path, c, busy=lambda: {rec})
    b.done(rec)
    assert b.run_once() == 0 and c.sent == []


def test_uploaded_list_survives_restart_and_size_change(tmp_path):
    p = put(tmp_path, "snapshots/2026-12-16/110000_check.jpg", age=120)
    c = FakeClient()
    Backup(tmp_path, c).run_once()
    assert len(c.sent) == 1
    b2 = Backup(tmp_path, c)  # restart
    assert b2.run_once() == 0
    p.write_bytes(b"bigger now")  # replaced (e.g. first part renamed to the full clip)
    os.utime(p, (time.time() - 60, time.time() - 60))
    assert b2.run_once() == 1 and len(c.sent) == 2


def test_compact_drops_pruned_files(tmp_path):
    a = put(tmp_path, "snapshots/2026-12-16/a.jpg", age=120)
    put(tmp_path, "snapshots/2026-12-16/b.jpg", age=120)
    b = Backup(tmp_path, FakeClient())
    b.run_once()
    a.unlink()
    b.compact()
    assert (tmp_path / "backup_uploaded.txt").read_text().splitlines() == ["snapshots/2026-12-16/b.jpg\t4"]


def test_failure_waits_longer_each_time_then_recovers(tmp_path):
    put(tmp_path, "snapshots/2026-12-16/a.jpg", age=120)
    put(tmp_path, "snapshots/2026-12-16/b.jpg", age=60)
    now = [time.time()]
    start = now[0]
    c = FakeClient()
    c.fail = "can't reach Cloudflare R2 (timed out)"
    results = []
    b = Backup(tmp_path, c, clock=lambda: now[0])
    b.on_result = lambda ok, reason: results.append((ok, reason))
    assert b.run_once() == 0
    assert b.failing_since == start and b.waiting == 2
    assert results == [(False, "can't reach Cloudflare R2 (timed out)")]
    now[0] += 10
    assert b.run_once() == 0 and len(results) == 1  # still waiting out the 30 s
    now[0] += 25
    b.run_once()
    assert len(results) == 2 and b._retry_at == now[0] + 60  # next wait doubled
    assert "2 file(s) waiting (can't reach" in b.summary()
    c.fail = None
    now[0] += 61
    assert b.run_once() == 2
    assert results[-1] == (True, "") and b.failing_since is None and b.summary() is None


def test_new_file_skips_the_wait(tmp_path):
    put(tmp_path, "snapshots/2026-12-16/a.jpg", age=120)
    c = FakeClient()
    c.fail = "down"
    b = Backup(tmp_path, c)
    b.run_once()
    c.fail = None
    b.done(put(tmp_path, "snapshots/2026-12-16/b.jpg", age=0))
    assert b.run_once() == 2


def test_file_gone_before_upload_is_fine(tmp_path):
    p = put(tmp_path, "clips/2026-12-16/1_motion_rest.mp4", age=0)

    class Gone(FakeClient):
        def put_file(self, key, path, content_type):
            raise FileNotFoundError(path)
    b = Backup(tmp_path, Gone())
    b.done(p)
    b.run_once()
    assert b.failing_since is None


# ------------------------------------------------------------------ settings


def test_backup_settings():
    base = {"DRY_RUN": "true"}
    assert not Config.from_env(base).backup_enabled
    cfg = Config.from_env({**base, **R2_ENV})
    assert cfg.backup_enabled and cfg.r2_bucket == "garagecam" and cfg.backup_alert_min == 30
    with pytest.raises(ConfigError, match="missing R2_SECRET_ACCESS_KEY"):
        Config.from_env({**base, **R2_ENV, "R2_SECRET_ACCESS_KEY": ""})
    with pytest.raises(ConfigError, match="R2_ACCOUNT_ID must be"):
        Config.from_env({**base, **R2_ENV, "R2_ACCOUNT_ID": "john@bartucz.com"})
    with pytest.raises(ConfigError, match="R2_BUCKET must be"):
        Config.from_env({**base, **R2_ENV, "R2_BUCKET": "Garage_Cam"})
    with pytest.raises(ConfigError, match="BACKUP_ALERT_MIN"):
        Config.from_env({**base, **R2_ENV, "BACKUP_ALERT_MIN": "0"})
    blank = Config.from_env({**base, "R2_ACCOUNT_ID": "", "R2_BUCKET": ""})
    assert blank.blank_defaults["R2_ACCOUNT_ID"] == "off (no off-site backup)"
    assert blank.blank_defaults["R2_BUCKET"] == "garagecam"


def test_check_config_line(monkeypatch, tmp_path):
    from garagecam import checks
    lines = []
    cfg = Config.from_env({"SIMULATE": "true", "DATA_DIR": str(tmp_path), "NETWATCH_ENABLED": "false"})
    checks.check_parts(cfg, out=lines.append)
    assert any("Off-site backup: off" in line for line in lines)
    monkeypatch.setattr(backup_mod.http.client, "HTTPSConnection", FakeConn)
    FakeConn.calls, FakeConn.status = [], 200
    cfg = Config.from_env({"SIMULATE": "true", "DATA_DIR": str(tmp_path), "NETWATCH_ENABLED": "false", **R2_ENV})
    lines.clear()
    checks.check_parts(cfg, out=lines.append)
    assert any("OK    Off-site backup (Cloudflare R2): wrote check/check-config.txt" in line for line in lines)
    assert FakeConn.calls[-1][2] == "/garagecam/check/check-config.txt"


# ------------------------------------------------------------------ app wiring


def make_gc(tmp_path, monkeypatch, **extra):
    pytest.importorskip("numpy")
    from garagecam import app as app_mod
    from garagecam.app import GarageCam
    env = {"SIMULATE": "true", "DATA_DIR": str(tmp_path), "ALERT_PHONE_NUMBERS": "+16125551111",
           "PUBLIC_BASE_URL": "https://garagecam.example", "MEDIA_SIGNING_SECRET": "s",
           "HEALTHCHECK_URL": "", **R2_ENV, **extra}
    gc = GarageCam(Config.from_env(env))
    monkeypatch.setattr(gc.notifier, "text", lambda body, picture=None, **k: None)
    monkeypatch.setattr(gc, "snapshot", lambda kind: None)

    def fake_join(parts, out):
        out.write_bytes(b"".join(p.read_bytes() for p in parts))
        return out
    monkeypatch.setattr(app_mod, "join_clips", fake_join)
    marked = []
    monkeypatch.setattr(gc.backup, "done", lambda p: marked.append(p.name))
    return gc, marked


def test_motion_clip_parts_backed_up_as_they_finish(tmp_path, monkeypatch):
    gc, marked = make_gc(tmp_path, monkeypatch)
    t = time.time()
    gc.motion_active = True
    gc._start_clip(t)
    assert len(gc._recording) == 1 and next(iter(gc._recording)).name.endswith("_first.mp4")
    gc._maybe_split(t + 11)
    assert marked and marked[0].endswith("_first.mp4")  # sent while the rest records
    assert next(iter(gc._recording)).name.endswith("_rest.mp4")
    gc._end_clip()
    gc._msgs.join()
    assert gc._recording == set()
    assert marked[-1].endswith("_motion.mp4") and len(marked) == 2


def test_cooldown_clip_backed_up_when_it_ends(tmp_path, monkeypatch):
    gc, marked = make_gc(tmp_path, monkeypatch, MOTION_ALERT_LEVEL="0")
    gc.motion_active = True
    gc._start_clip(time.time())
    gc._end_clip()
    assert len(marked) == 1 and marked[0].endswith("_motion.mp4")


def test_backup_part_fails_only_after_alert_minutes(tmp_path, monkeypatch):
    gc, _ = make_gc(tmp_path, monkeypatch)
    b = gc.backup
    b.waiting = 3
    b.failing_since = time.time() - 60
    gc._backup_result(False, "timed out")
    assert gc.health.is_ok("backup")
    b.failing_since = time.time() - 31 * 60
    gc._backup_result(False, "timed out")
    assert not gc.health.is_ok("backup")
    assert gc.health.parts["backup"].reason == "3 file(s) not copied off the Pi (timed out)"
    gc._backup_result(True, "")
    assert gc.health.is_ok("backup")


def test_daily_text_mentions_waiting_files(tmp_path, monkeypatch):
    gc, _ = make_gc(tmp_path, monkeypatch)
    gc.backup.waiting = 4
    assert "Off-site backup: 4 file(s) waiting." in gc.daily_text(gc.status())
    gc.backup.waiting = 0
    assert "Off-site backup" not in gc.daily_text(gc.status())
