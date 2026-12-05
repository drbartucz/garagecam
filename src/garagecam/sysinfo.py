"""Health numbers for the daily check text and the status page."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


def cpu_temp_c() -> float | None:
    try:
        return int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000.0
    except (OSError, ValueError):
        return None


def uptime_text() -> str | None:
    try:
        secs = float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None
    days, rem = divmod(int(secs), 86400)
    hours, rem = divmod(rem, 3600)
    return f"{days}d {hours}h" if days else f"{hours}h {rem // 60}m"


def wifi_dbm(interface: str | None = None) -> float | None:
    """Signal level from /proc/net/wireless (the strongest interface if none named)."""
    try:
        lines = Path("/proc/net/wireless").read_text().splitlines()[2:]
    except OSError:
        return None
    best = None
    for line in lines:
        name, _, rest = line.partition(":")
        if interface and name.strip() != interface:
            continue
        try:
            level = float(rest.split()[2].rstrip("."))
        except (IndexError, ValueError):
            continue
        best = level if best is None else max(best, level)
    return best


def throttled() -> str | None:
    """Pi firmware flags: anything but 0x0 means under-voltage or overheating happened."""
    try:
        out = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=5).stdout
        return out.strip().split("=")[-1] or None
    except (OSError, subprocess.SubprocessError):
        return None


def disk(path: Path) -> tuple[float, float]:
    usage = shutil.disk_usage(path)
    return usage.free / 1e9, usage.total / 1e9
