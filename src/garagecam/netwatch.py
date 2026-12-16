"""Network watchdog: turn the Pi's WiFi on when the wired link stops working.

The Pi plugs into the UniFi Device Bridge, so when the bridge's wireless link to
the house drops, eth0 still has a cable link: NetworkManager can't see the
failure. So this pings the router and the internet over eth0 only, every
NETWATCH_INTERVAL_SEC. After NETWATCH_FAILS misses in a row it turns the WiFi
radio on (NetworkManager joins the saved WiFi profile; its route metric is
higher than Ethernet's, so Ethernet wins again as soon as it works). While on
WiFi it keeps testing eth0, and once eth0 has worked for NETWATCH_RECOVER_SEC
it turns the WiFi radio off again.

Wired counts as working when the router OR an internet host answers over eth0.
If the router answers but the internet doesn't, that's an internet outage, and
WiFi (through the same router) wouldn't help, so it stays on wired.

Runs as root from its own systemd unit (garagecam-netwatch.service), separate
from the main app, so a stuck camera or full disk can't stop it. Standard
library only. The main app reads the state file it writes and texts once when
the Pi moves to the WiFi backup and once when it's back on wired.

    sudo python3 -m garagecam.netwatch --env-file /home/jbartucz/garagecam/.env
    python3 -m garagecam.netwatch --status      (prints the current state)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("garagecam.netwatch")

STATE_FILE = Path("/run/garagecam-net/state.json")
WIFI_RECONNECT_SEC = 60  # on WiFi but not joined: ask NetworkManager to connect again this often
ETH_RECONNECT_SEC = 300  # on WiFi and eth0 has no address: ask NetworkManager to reconnect it


@dataclass
class Settings:
    interface: str = "eth0"
    hosts: list[str] = field(default_factory=lambda: ["1.1.1.1", "8.8.8.8"])
    interval_sec: float = 30.0
    fails: int = 3
    recover_sec: float = 120.0
    wifi_connection: str = ""  # NetworkManager profile name; blank = let NetworkManager pick
    enabled: bool = True

    @classmethod
    def from_env(cls, env: dict[str, str]) -> "Settings":
        def get(name: str) -> str:
            return (env.get(name) or "").strip()

        s = cls()
        if get("NETWATCH_ENABLED"):
            s.enabled = get("NETWATCH_ENABLED").lower() in {"1", "true", "yes", "on"}
        if get("NETWATCH_INTERFACE"):
            s.interface = get("NETWATCH_INTERFACE")
        if get("NETWATCH_HOSTS"):
            s.hosts = [h.strip() for h in re.split(r"[,\s]+", get("NETWATCH_HOSTS")) if h.strip()]
        if get("NETWATCH_INTERVAL_SEC"):
            s.interval_sec = float(get("NETWATCH_INTERVAL_SEC"))
        if get("NETWATCH_FAILS"):
            s.fails = int(get("NETWATCH_FAILS"))
        if get("NETWATCH_RECOVER_SEC"):
            s.recover_sec = float(get("NETWATCH_RECOVER_SEC"))
        s.wifi_connection = get("NETWATCH_WIFI_CONNECTION")
        problems = []
        if not 5 <= s.interval_sec <= 600:
            problems.append("NETWATCH_INTERVAL_SEC must be 5-600")
        if not 1 <= s.fails <= 100:
            problems.append("NETWATCH_FAILS must be 1-100")
        if not 0 <= s.recover_sec <= 3600:
            problems.append("NETWATCH_RECOVER_SEC must be 0-3600")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,14}", s.interface):
            problems.append(f"NETWATCH_INTERFACE {s.interface!r} isn't an interface name")
        for h in s.hosts:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,252}", h):
                problems.append(f"NETWATCH_HOSTS entry {h!r} isn't a host name or address")
        if problems:
            raise ValueError("; ".join(problems))
        return s


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=value lines, like python-dotenv: # comments, optional quotes, 'export '."""
    env: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as err:
        log.warning("Can't read %s (%s); using defaults", path, err)
        return env
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].strip()
        env[key] = value
    return env


class Watch:
    """The decision logic, without any commands, so it can be tested.

    step() takes one probe result and returns "wifi_on", "wifi_off" or None.
    mode is "wired" or "wifi" (on the WiFi backup)."""

    def __init__(self, fails: int, recover_checks: int, clock=time.time):
        self.fails = fails
        self.recover_checks = max(1, recover_checks)
        self._clock = clock
        self.mode = "wired"
        self.bad = 0  # misses in a row on wired
        self.good = 0  # successes in a row while on WiFi (or with the radio on)
        self.since = clock()

    def step(self, wired_ok: bool, radio_on: bool) -> str | None:
        if self.mode == "wired":
            if wired_ok:
                self.bad = 0
                if radio_on:  # left on by a reboot mid-fallback, or by hand
                    self.good += 1
                    if self.good >= self.recover_checks:
                        self.good = 0
                        return "wifi_off"
                else:
                    self.good = 0
                return None
            self.good = 0
            self.bad += 1
            if self.bad >= self.fails:
                self.mode, self.since, self.bad = "wifi", self._clock(), 0
                return "wifi_on"
            return None
        # mode == "wifi"
        if wired_ok:
            self.good += 1
            if self.good >= self.recover_checks:
                self.mode, self.since, self.good = "wired", self._clock(), 0
                return "wifi_off"
            return None
        self.good = 0
        return None if radio_on else "wifi_on"  # someone turned it off: back on


# --------------------------------------------------------------------------- system commands


def run(cmd: list[str], timeout: float = 20) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def gateway(interface: str) -> str | None:
    try:
        out = run(["ip", "-4", "route", "show", "default", "dev", interface], 5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"\bvia (\S+)", out)
    return m.group(1) if m else None


def has_ipv4(interface: str) -> bool:
    try:
        return "inet " in run(["ip", "-4", "addr", "show", "dev", interface], 5).stdout
    except (OSError, subprocess.SubprocessError):
        return False


def ping(interface: str, host: str) -> bool:
    """One ping bound to the interface, so it can't sneak out over WiFi."""
    try:
        return run(["ping", "-n", "-q", "-c", "1", "-W", "2", "-I", interface, host], 10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def radio_on() -> bool:
    try:
        return run(["nmcli", "radio", "wifi"], 10).stdout.strip() == "enabled"
    except (OSError, subprocess.SubprocessError):
        return False


def wifi_device() -> tuple[str | None, str | None]:
    """(device, connection) of the WiFi device NetworkManager has connected, or (device, None)."""
    try:
        out = run(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device"], 10).stdout
    except (OSError, subprocess.SubprocessError):
        return None, None
    dev = None
    for line in out.splitlines():
        parts = re.split(r"(?<!\\):", line)
        if len(parts) >= 4 and parts[1] == "wifi":
            dev = dev or parts[0]
            if parts[2] == "connected":
                return parts[0], parts[3].replace("\\:", ":")
    return dev, None


def wifi_signal() -> int | None:
    """Signal (0-100) of the access point the Pi is joined to."""
    try:
        out = run(["nmcli", "-t", "-f", "IN-USE,SIGNAL", "device", "wifi", "list", "--rescan", "no"], 10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        if line.startswith("*:"):
            try:
                return int(line.split(":")[1])
            except ValueError:
                return None
    return None


class Probe:
    def __init__(self, s: Settings):
        self.s = s
        self.last_gateway: str | None = None

    def wired_ok(self) -> tuple[bool, str]:
        gw = gateway(self.s.interface) or self.last_gateway
        if gw:
            self.last_gateway = gw
        targets = ([gw] if gw else []) + [h for h in self.s.hosts if h != gw]
        for host in targets:
            if ping(self.s.interface, host):
                return True, f"{host} answered over {self.s.interface}"
        if not targets:
            return False, f"{self.s.interface} has no router and no hosts to test"
        return False, f"no answer over {self.s.interface} from {', '.join(targets)}"


# --------------------------------------------------------------------------- state file


def write_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def read_state(path: Path = STATE_FILE) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# --------------------------------------------------------------------------- service


class NetWatch:
    def __init__(self, s: Settings, state_file: Path = STATE_FILE):
        self.s = s
        self.state_file = state_file
        recover = round(s.recover_sec / s.interval_sec) if s.recover_sec else 1
        self.watch = Watch(s.fails, recover)
        self.probe = Probe(s)
        self._stop = threading.Event()
        self._last_wifi_kick = 0.0
        self._last_eth_kick = 0.0
        self.detail = ""

    def wifi_on(self) -> None:
        log.warning("Wired network not working (%s): turning WiFi on", self.detail)
        r = run(["nmcli", "radio", "wifi", "on"])
        if r.returncode:
            log.error("nmcli radio wifi on failed: %s", r.stderr.strip())
        self._last_wifi_kick = time.time()
        if self.s.wifi_connection:
            time.sleep(5)
            self.connect_wifi()

    def connect_wifi(self) -> None:
        """Ask NetworkManager to join WiFi: the named profile, else its best saved one."""
        self._last_wifi_kick = time.time()
        if self.s.wifi_connection:
            cmd = ["nmcli", "connection", "up", "id", self.s.wifi_connection]
        else:
            dev, _ = wifi_device()
            if not dev:
                log.error("No WiFi device found")
                return
            cmd = ["nmcli", "device", "connect", dev]
        r = run(cmd, 60)
        if r.returncode:
            log.error("%s failed: %s", " ".join(cmd), (r.stderr or r.stdout).strip())

    def wifi_off(self) -> None:
        log.warning("Wired network working again (%s): turning WiFi off", self.detail)
        r = run(["nmcli", "radio", "wifi", "off"])
        if r.returncode:
            log.error("nmcli radio wifi off failed: %s", r.stderr.strip())

    def tick(self) -> dict:
        ok, self.detail = self.probe.wired_ok()
        radio = radio_on()
        action = self.watch.step(ok, radio)
        if action == "wifi_on":
            self.wifi_on()
            radio = True
        elif action == "wifi_off":
            self.wifi_off()
            radio = False
        now = time.time()
        dev, conn = wifi_device() if radio else (None, None)
        if self.watch.mode == "wifi":
            if radio and not conn and now - self._last_wifi_kick >= WIFI_RECONNECT_SEC:
                log.warning("WiFi is on but not joined; asking NetworkManager to connect")
                self.connect_wifi()
                dev, conn = wifi_device()
            if not has_ipv4(self.s.interface) and now - self._last_eth_kick >= ETH_RECONNECT_SEC:
                self._last_eth_kick = now
                log.info("%s has no address; asking NetworkManager to reconnect it", self.s.interface)
                run(["nmcli", "device", "connect", self.s.interface], 60)
        state = {
            "mode": self.watch.mode,  # wired | wifi
            "since": self.watch.since,
            "updated": now,
            "wired_ok": ok,
            "detail": self.detail,
            "wifi_radio": radio,
            "wifi_connection": conn,
            "wifi_signal": wifi_signal() if conn else None,
            "interval_sec": self.s.interval_sec,
        }
        try:
            write_state(self.state_file, state)
        except OSError as err:
            log.error("Can't write %s: %s", self.state_file, err)
        return state

    def run_forever(self) -> None:
        log.info("Watching %s every %g s: WiFi on after %d misses, off after %g s working",
                 self.s.interface, self.s.interval_sec, self.s.fails, self.s.recover_sec)
        while not self._stop.is_set():
            started = time.time()
            try:
                self.tick()
            except Exception:
                log.exception("Network check failed")
            self._stop.wait(max(1.0, self.s.interval_sec - (time.time() - started)))

    def stop(self, *_):
        self._stop.set()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m garagecam.netwatch", description=__doc__.splitlines()[0])
    ap.add_argument("--env-file", type=Path, help="the garagecam .env (NETWATCH_* settings)")
    ap.add_argument("--state-file", type=Path, default=STATE_FILE)
    ap.add_argument("--status", action="store_true", help="print the current state and exit")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if args.status:
        state = read_state(args.state_file)
        if not state:
            print(f"No state in {args.state_file}: is garagecam-netwatch running?")
            return 1
        age = time.time() - state.get("updated", 0)
        print(json.dumps(state, indent=2))
        print(f"(updated {age:.0f} s ago)")
        return 0
    env = read_env_file(args.env_file) if args.env_file else {}
    env = {**env, **{k: v for k, v in os.environ.items() if k.startswith("NETWATCH_")}}
    try:
        s = Settings.from_env(env)
    except ValueError as err:
        log.error("Bad setting: %s", err)
        return 2
    if not s.enabled:
        log.info("NETWATCH_ENABLED=false: not watching")
        return 0
    nw = NetWatch(s, args.state_file)
    signal.signal(signal.SIGTERM, nw.stop)
    signal.signal(signal.SIGINT, nw.stop)
    nw.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
