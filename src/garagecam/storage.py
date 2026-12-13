"""Where files go, the event log, and the 30-day cleanup.

Layout under DATA_DIR:
  clips/YYYY-MM-DD/HHMMSS_motion.mp4
  snapshots/YYYY-MM-DD/HHMMSS_<kind>.jpg
  temps/YYYY-MM-DD.csv          one row per minute
  events/YYYY-MM-DD.jsonl       alarms, motion, texts
  state.json                    small bits that must survive a restart
"""

from __future__ import annotations

import csv
import json
import logging
import os
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)

PRUNED_DIRS = ("clips", "snapshots", "temps", "events")
DRIVE_ROOTS = ("/mnt", "/media")  # a DATA_DIR under these must be on a mounted drive


def check_mounted(data_dir: Path, roots=DRIVE_ROOTS) -> None:
    """Raise OSError if data_dir is under /mnt or /media but no drive is mounted
    there. Otherwise files would quietly fill the boot drive's empty mount folder."""
    if os.name != "posix":
        return
    path = Path(os.path.abspath(data_dir))
    for root in map(Path, roots):
        if path == root or root not in path.parents:
            continue
        p = path
        while p != root:
            if p.exists() and os.path.ismount(p):
                return
            p = p.parent
        raise OSError(f"{data_dir} is under {root} but no drive is mounted there")


class Storage:
    def __init__(self, data_dir: Path, retention_days: int = 30, min_free_gb: float = 5.0):
        self.root = Path(data_dir)
        self.retention_days = retention_days
        self.min_free_gb = min_free_gb
        self._lock = threading.Lock()
        # Called after each log write with None, or the OSError if it failed
        # (disk full, drive gone). Set by the app to track storage health.
        self.on_write = None
        check_mounted(self.root)
        for d in PRUNED_DIRS:
            (self.root / d).mkdir(parents=True, exist_ok=True)

    def _stamp(self, now: datetime | None = None) -> tuple[str, str]:
        now = now or datetime.now()
        return now.strftime("%Y-%m-%d"), now.strftime("%H%M%S")

    def snapshot_path(self, kind: str) -> Path:
        day, hms = self._stamp()
        return self.root / "snapshots" / day / f"{hms}_{kind}.jpg"

    def clip_path(self) -> Path:
        day, hms = self._stamp()
        return self.root / "clips" / day / f"{hms}_motion.mp4"

    # ----------------------------------------------------------------- logs

    def _wrote(self, err: OSError | None) -> None:
        if err is not None:
            log.error("Can't write to %s: %s", self.root, err)
        if self.on_write:
            self.on_write(err)

    def log_event(self, kind: str, **data) -> None:
        day, _ = self._stamp()
        row = {"ts": time.time(), "time": datetime.now().isoformat(timespec="seconds"), "kind": kind, **data}
        try:
            with self._lock, open(self.root / "events" / f"{day}.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(row, default=str) + "\n")
        except OSError as err:
            return self._wrote(err)
        self._wrote(None)

    def events_since(self, since_ts: float) -> list[dict]:
        out = []
        for path in sorted((self.root / "events").glob("*.jsonl"))[-3:]:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if row.get("ts", 0) >= since_ts:
                        out.append(row)
        return out

    def log_temp(self, temp_f: float, humidity: float | None) -> None:
        day, _ = self._stamp()
        path = self.root / "temps" / f"{day}.csv"
        new = not path.exists()
        try:
            with self._lock, open(path, "a", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(["time", "temp_f", "humidity"])
                w.writerow([datetime.now().isoformat(timespec="seconds"), f"{temp_f:.1f}",
                            "" if humidity is None else f"{humidity:.1f}"])
        except OSError as err:
            return self._wrote(err)
        self._wrote(None)

    def temps_since(self, since_ts: float) -> list[tuple[float, float]]:
        """(timestamp, °F) rows logged since since_ts, oldest first."""
        out = []
        for path in sorted((self.root / "temps").glob("*.csv"))[-2:]:
            try:
                with open(path, newline="", encoding="utf-8") as f:
                    for row in csv.DictReader(f):
                        try:
                            ts = datetime.fromisoformat(row["time"]).timestamp()
                            if ts >= since_ts:
                                out.append((ts, float(row["temp_f"])))
                        except (KeyError, TypeError, ValueError):
                            continue
            except OSError:
                continue
        return out

    # ----------------------------------------------------------------- state

    def load_state(self) -> dict:
        try:
            return json.loads((self.root / "state.json").read_text())
        except (OSError, ValueError):
            return {}

    def save_state(self, **updates) -> None:
        with self._lock:
            state = self.load_state()
            state.update(updates)
            tmp = self.root / "state.json.tmp"
            tmp.write_text(json.dumps(state))
            os.replace(tmp, self.root / "state.json")

    # ----------------------------------------------------------------- cleanup

    def free_gb(self) -> float:
        return shutil.disk_usage(self.root).free / 1e9

    def prune(self, now: float | None = None) -> int:
        """Delete files older than retention_days, then oldest clips if the disk is
        nearly full. Returns how many files were removed."""
        now = now or time.time()
        cutoff = now - self.retention_days * 86400
        removed = 0
        for d in PRUNED_DIRS:
            for path in (self.root / d).rglob("*"):
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
                    removed += 1
        clips = sorted((p for p in (self.root / "clips").rglob("*.mp4")), key=lambda p: p.stat().st_mtime)
        while clips and self.free_gb() < self.min_free_gb:
            clips.pop(0).unlink(missing_ok=True)
            removed += 1
        for d in PRUNED_DIRS:
            for sub in sorted((self.root / d).glob("*"), reverse=True):
                if sub.is_dir() and not any(sub.iterdir()):
                    sub.rmdir()
        if removed:
            log.info("Cleanup removed %d old files", removed)
        return removed

    def list_clips(self, limit_days: int = 30) -> dict[str, list[str]]:
        days = sorted((p for p in (self.root / "clips").glob("*") if p.is_dir()), reverse=True)[:limit_days]
        return {d.name: sorted((f.name for f in d.glob("*.mp4")), reverse=True) for d in days}
