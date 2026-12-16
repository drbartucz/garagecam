"""Off-site backup: copy each clip and picture to Cloudflare R2 as soon as it's saved.

The Pi's flash drive sits in the garage, so a fire would take the footage with it.
Every finished file under clips/ and snapshots/ is uploaded to an R2 bucket (S3
API, signed with AWS Signature Version 4 using only the standard library, so no
new package is needed on the Pi). R2 deletes old copies by itself through a
lifecycle rule on the bucket (30 days, set in the Cloudflare dashboard/API, not
here); the Pi never deletes anything in R2.

How a file gets picked:
- The app calls done(path) the moment a file is finished (a motion picture, a
  motion alert's short first clip, the joined full clip). Those go first.
- Every SCAN_SEC the worker also looks through clips/ and snapshots/ for files
  not uploaded yet, newest first, so nothing is missed: clips outside an alert,
  uploads that failed while the network was down, files saved before a restart.
  A file still being written is left until it hasn't changed for SETTLE_SEC; the
  clip being recorded right now (busy()) is always skipped.
- Uploaded files are listed in DATA_DIR/backup_uploaded.txt (path and size), so a
  restart doesn't upload them again. A file that changes size is uploaded again.

When uploads fail, the worker waits (30 s, doubling to 10 min) and tries again.
on_result(ok, reason) tells the app, which reports "Off-site backup" as not
working once files have been waiting BACKUP_ALERT_MIN without a successful upload.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import logging
import re
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)

SCAN_SEC = 60  # how often to look for files not uploaded yet
SETTLE_SEC = 20  # a file must be unchanged this long before a scan picks it up
PART_SETTLE_SEC = 600  # a clip's "_rest" part is normally joined and deleted; upload it only if left over
RETRY_MIN_SEC = 30
RETRY_MAX_SEC = 600
TIMEOUT_SEC = 120
BACKED_UP_DIRS = ("clips", "snapshots")
SUFFIXES = {".mp4": "video/mp4", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
DONE_FILE = "backup_uploaded.txt"


class UploadError(Exception):
    pass


# --------------------------------------------------------------------------- signing


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def quote_key(key: str) -> str:
    """An object key as it goes in the URL path (S3 rules: keep / and unreserved)."""
    return urllib.parse.quote(key, safe="/-_.~")


def sign(method: str, host: str, path: str, headers: dict[str, str], payload_sha256: str,
         access_key: str, secret_key: str, when: datetime, region: str = "auto",
         service: str = "s3") -> dict[str, str]:
    """Headers for an AWS Signature Version 4 request (no query string).

    path is already URL-encoded. Returns headers plus Host, X-Amz-Date,
    X-Amz-Content-Sha256 and Authorization."""
    amz_date = when.strftime("%Y%m%dT%H%M%SZ")
    day = when.strftime("%Y%m%d")
    all_headers = {**headers, "host": host, "x-amz-date": amz_date, "x-amz-content-sha256": payload_sha256}
    canon = {k.lower().strip(): " ".join(str(v).split()) for k, v in all_headers.items()}
    names = sorted(canon)
    signed_headers = ";".join(names)
    canonical_request = "\n".join([
        method, path, "",
        "".join(f"{n}:{canon[n]}\n" for n in names),
        signed_headers, payload_sha256,
    ])
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope,
                         hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()])
    key = _hmac(_hmac(_hmac(_hmac(("AWS4" + secret_key).encode("utf-8"), day), region), service), "aws4_request")
    signature = hmac.new(key, to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    out = dict(headers)
    out.update({"Host": host, "X-Amz-Date": amz_date, "X-Amz-Content-Sha256": payload_sha256,
                "Authorization": f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
                                 f"SignedHeaders={signed_headers}, Signature={signature}"})
    return out


# --------------------------------------------------------------------------- R2 client


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class R2Client:
    """Puts files in one R2 bucket through its S3 API."""

    def __init__(self, account_id: str, bucket: str, access_key: str, secret_key: str,
                 timeout: float = TIMEOUT_SEC):
        self.host = f"{account_id}.r2.cloudflarestorage.com"
        self.bucket = bucket
        self.access_key = access_key
        self.secret_key = secret_key
        self.timeout = timeout

    def _request(self, method: str, key: str, body, length: int, sha: str, content_type: str) -> None:
        path = f"/{self.bucket}/{quote_key(key)}"
        headers = sign(method, self.host, path, {"Content-Type": content_type, "Content-Length": str(length)},
                       sha, self.access_key, self.secret_key, datetime.now(timezone.utc))
        conn = http.client.HTTPSConnection(self.host, timeout=self.timeout)
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            text = resp.read(2000).decode("utf-8", "replace")
        except OSError as err:
            raise UploadError(f"can't reach Cloudflare R2 ({err})") from err
        finally:
            conn.close()
        if resp.status >= 300:
            raise UploadError(f"R2 refused the upload: HTTP {resp.status} {_r2_error(text)}".strip())

    def put_file(self, key: str, path: Path, content_type: str) -> int:
        """Upload path as key. Returns the size sent. Raises UploadError or OSError."""
        sha = file_sha256(path)
        size = path.stat().st_size
        with open(path, "rb") as f:
            self._request("PUT", key, f, size, sha, content_type)
        return size

    def put_bytes(self, key: str, data: bytes, content_type: str = "text/plain") -> None:
        self._request("PUT", key, data, len(data), hashlib.sha256(data).hexdigest(), content_type)


def _r2_error(xml: str) -> str:
    """The <Code> and <Message> of an S3 error body, if there is one."""
    code = re.search(r"<Code>(.*?)</Code>", xml or "")
    msg = re.search(r"<Message>(.*?)</Message>", xml or "")
    return ": ".join(m.group(1) for m in (code, msg) if m)


# --------------------------------------------------------------------------- worker


class Backup:
    """Uploads finished clips and pictures under data_dir to R2, in its own thread."""

    def __init__(self, data_dir: Path, client, busy=lambda: set(), clock=time.time):
        self.root = Path(data_dir)
        self.client = client
        self.busy = busy  # paths being recorded right now: never uploaded
        self._clock = clock
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._urgent: list[Path] = []
        self.uploaded: dict[str, int] = {}  # relative path -> size uploaded
        self.on_result = None  # on_result(ok: bool, reason: str)
        self.waiting = 0  # files found but not uploaded yet (last scan)
        self.last_ok = 0.0
        self.failing_since: float | None = None
        self.last_error = ""
        self._retry_at = 0.0
        self._delay = RETRY_MIN_SEC
        self._thread: threading.Thread | None = None
        self._load()

    # ---- the uploaded list

    @property
    def done_file(self) -> Path:
        return self.root / DONE_FILE

    def _load(self) -> None:
        try:
            lines = self.done_file.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        for line in lines:
            rel, _, size = line.rpartition("\t")
            if rel and size.isdigit():
                self.uploaded[rel] = int(size)

    def _remember(self, rel: str, size: int) -> None:
        with self._lock:
            self.uploaded[rel] = size
            try:
                with open(self.done_file, "a", encoding="utf-8") as f:
                    f.write(f"{rel}\t{size}\n")
            except OSError as err:
                log.warning("Can't write %s: %s", self.done_file, err)

    def compact(self) -> None:
        """Drop files the Pi has since deleted (retention) from the uploaded list."""
        with self._lock:
            keep = {rel: size for rel, size in self.uploaded.items() if (self.root / rel).exists()}
            if len(keep) == len(self.uploaded) and self.done_file.exists():
                return
            self.uploaded = keep
            tmp = self.done_file.with_suffix(".tmp")
            try:
                tmp.write_text("".join(f"{r}\t{s}\n" for r, s in keep.items()), encoding="utf-8")
                tmp.replace(self.done_file)
            except OSError as err:
                log.warning("Can't rewrite %s: %s", self.done_file, err)

    # ---- choosing files

    def _rel(self, path: Path) -> str | None:
        try:
            rel = Path(path).resolve().relative_to(self.root.resolve()).as_posix()
        except (ValueError, OSError):
            return None
        return rel if rel.split("/", 1)[0] in BACKED_UP_DIRS else None

    def _needs_upload(self, path: Path, now: float, urgent: bool = False) -> bool:
        if path.suffix.lower() not in SUFFIXES or ".joining" in path.name:
            return False
        try:
            st = path.stat()
        except OSError:
            return False
        if st.st_size == 0:
            return False
        rel = self._rel(path)
        if rel is None or self.uploaded.get(rel) == st.st_size:
            return False
        if urgent:
            return True
        settle = PART_SETTLE_SEC if path.stem.endswith("_rest") else SETTLE_SEC
        return now - st.st_mtime >= settle

    def pending(self, now: float | None = None) -> list[Path]:
        """Files to upload, the ones the app marked done first, then newest first."""
        now = self._clock() if now is None else now
        busy = {Path(p).resolve() for p in self.busy() if p}
        with self._lock:
            urgent, self._urgent = self._urgent, []
        out: list[Path] = []
        seen: set[Path] = set()
        for p in urgent:
            rp = Path(p).resolve()
            if rp not in busy and rp not in seen and self._needs_upload(rp, now, urgent=True):
                out.append(rp)
                seen.add(rp)
        found = []
        for d in BACKED_UP_DIRS:
            base = self.root / d
            if not base.is_dir():
                continue
            for p in base.rglob("*"):
                rp = p.resolve()
                if rp in busy or rp in seen or not p.is_file():
                    continue
                if self._needs_upload(rp, now):
                    found.append(rp)
        found.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
        out.extend(found)
        self.waiting = len(out)
        return out

    def done(self, path) -> None:
        """A file is finished: upload it before anything else."""
        if path is None:
            return
        with self._lock:
            self._urgent.append(Path(path))
        self._retry_at = 0.0  # a new file is worth trying now, even after a failure
        self._wake.set()

    # ---- uploading

    def upload(self, path: Path) -> bool:
        rel = self._rel(path)
        if rel is None:
            return False
        try:
            size = self.client.put_file(rel, path, SUFFIXES[path.suffix.lower()])
        except FileNotFoundError:
            return True  # deleted (joined or pruned) before we got to it: nothing to back up
        self._remember(rel, size)
        log.info("Backed up %s (%.1f MB)", rel, size / 1e6)
        return True

    def run_once(self) -> int:
        """Upload what is waiting. Returns the number uploaded; stops at the first failure."""
        now = self._clock()
        if now < self._retry_at:
            return 0
        sent = 0
        for path in self.pending(now):
            if self._stop.is_set():
                break
            try:
                self.upload(path)
            except Exception as err:
                self._failed(err)
                return sent
            sent += 1
            self.waiting = max(0, self.waiting - 1)
        self._succeeded(sent)
        return sent

    def _succeeded(self, sent: int) -> None:
        if sent:
            self.last_ok = self._clock()
        self.failing_since = None
        self.last_error = ""
        self._delay = RETRY_MIN_SEC
        self._retry_at = 0.0
        if self.on_result:
            self.on_result(True, "")

    def _failed(self, err: Exception) -> None:
        now = self._clock()
        reason = str(err) or err.__class__.__name__
        if self.failing_since is None:
            self.failing_since = now
            log.warning("Backup upload failed: %s", reason)
        self.last_error = reason
        self._retry_at = now + self._delay
        self._delay = min(self._delay * 2, RETRY_MAX_SEC)
        if self.on_result:
            self.on_result(False, reason)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:
                log.exception("Backup worker error")
            wait = SCAN_SEC
            if self._retry_at:
                wait = max(1.0, min(wait, self._retry_at - self._clock()))
            self._wake.wait(wait)
            self._wake.clear()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="backup", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def summary(self) -> str | None:
        """A line for the daily check, or None when nothing is waiting."""
        if self.failing_since is not None:
            return f"Off-site backup: {self.waiting} file(s) waiting ({self.last_error})."
        if self.waiting:
            return f"Off-site backup: {self.waiting} file(s) waiting."
        return None


def make_client(cfg) -> R2Client:
    return R2Client(cfg.r2_account_id, cfg.r2_bucket, cfg.r2_access_key_id, cfg.r2_secret_access_key)


def check(cfg) -> str:
    """--check-config: write a small file to the bucket."""
    when = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    make_client(cfg).put_bytes("check/check-config.txt", f"garagecam --check-config at {when}\n".encode())
    return f"wrote check/check-config.txt to bucket {cfg.r2_bucket}"

