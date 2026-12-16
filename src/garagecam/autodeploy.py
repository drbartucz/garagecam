"""Auto-deploy: when GitHub's main has a new commit, update the Pi and restart.

A systemd timer (deploy/garagecam-deploy.timer) runs this once a minute. Each run
asks GitHub which commit the branch is on (one `git ls-remote`, about 1 KB) and
stops there, quietly, when the Pi already has it. When there's a new commit it:

  1. waits if an alarm is active or the siren is on (it asks the running app),
  2. refuses if the Pi's copy has edited tracked files or commits that aren't on
     GitHub (it never throws away work on the Pi),
  3. fast-forwards to the new commit,
  4. reinstalls Python packages if requirements.txt or pyproject.toml changed,
     and rewrites the installed systemd units if deploy/ changed,
  5. checks the new code imports and the .env still loads,
  6. restarts garagecam (and garagecam-netwatch, if enabled) and checks they are
     still running AUTODEPLOY_SETTLE_SEC later.

It texts the alert numbers (and emails, like every text) after each update, by
AUTODEPLOY_TEXT_LEVEL: 0 none, 1 failures only, 2 failures and successes. A
failure text gives the commit and the reason. On a failure it rolls back to the
commit that was running before (unless AUTODEPLOY_ROLLBACK=false). A commit that failed is not tried again until there's a newer
one (or you run with --retry).

Runs as root (to restart services) from the system python3, standard library
only: don't import other garagecam modules. git and pip run as the repo's owner
(the child process switches user itself, so no PAM session lines in the journal).

    sudo python3 -m garagecam.autodeploy --repo /home/jbartucz/garagecam
    sudo python3 -m garagecam.autodeploy --repo ... --retry   (try a failed commit again)
    python3 -m garagecam.autodeploy --repo ... --status       (print the last result)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import pwd
import re
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

log = logging.getLogger("garagecam.autodeploy")

STATE_FILE = Path("/var/lib/garagecam-deploy/state.json")
SERVICES = ("garagecam", "garagecam-netwatch")
UNIT_DIR = Path("/etc/systemd/system")
PIP_FILES = {"requirements.txt", "pyproject.toml"}
SMOKE_TEST = (
    "import os, sys\n"
    "from dotenv import load_dotenv\n"
    "load_dotenv(sys.argv[1])\n"
    "import garagecam.app, garagecam.web, garagecam.netwatch, garagecam.checks\n"
    "from garagecam.config import Config\n"
    "Config.from_env()\n"
)


def _truthy(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    enabled: bool = True
    branch: str = "main"
    rollback: bool = True
    text_level: int = 2  # 0 no messages, 1 failures only, 2 failures and successes
    settle_sec: float = 30.0
    web_port: int = 8080

    @classmethod
    def from_env(cls, env: dict[str, str]) -> "Settings":
        def get(name: str) -> str:
            return (env.get(name) or "").strip()

        s = cls()
        if get("AUTODEPLOY_ENABLED"):
            s.enabled = _truthy(get("AUTODEPLOY_ENABLED"))
        if get("AUTODEPLOY_BRANCH"):
            s.branch = get("AUTODEPLOY_BRANCH")
        if get("AUTODEPLOY_ROLLBACK"):
            s.rollback = _truthy(get("AUTODEPLOY_ROLLBACK"))
        if get("AUTODEPLOY_TEXT_LEVEL"):
            try:
                s.text_level = int(get("AUTODEPLOY_TEXT_LEVEL"))
            except ValueError:
                s.text_level = -1
        if get("AUTODEPLOY_SETTLE_SEC"):
            s.settle_sec = float(get("AUTODEPLOY_SETTLE_SEC"))
        if get("WEB_PORT"):
            s.web_port = int(get("WEB_PORT"))
        problems = []
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}", s.branch) or ".." in s.branch:
            problems.append(f"AUTODEPLOY_BRANCH {s.branch!r} isn't a branch name")
        if s.text_level not in (0, 1, 2):
            problems.append("AUTODEPLOY_TEXT_LEVEL must be 0 (no messages), 1 (failures only) or 2 (both)")
        if not 5 <= s.settle_sec <= 600:
            problems.append("AUTODEPLOY_SETTLE_SEC must be 5-600")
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


class DeployError(Exception):
    """A step failed. The message is plain text that goes into the alert."""


@dataclass
class Result:
    rc: int
    out: str


Runner = Callable[..., Result]


def make_runner(owner: str) -> Runner:
    """run(args, as_owner=False, timeout=120, cwd=None) for the real Pi.

    as_owner runs the command as the repo's owner (git and pip must not write
    root-owned files into the repo or its venv)."""
    me = pwd.getpwuid(os.getuid()).pw_name
    pw = pwd.getpwnam(owner)
    # Switch user in the child directly (not runuser/su): no PAM session, so the
    # journal doesn't get "session opened/closed" lines every minute.
    as_user = dict(user=pw.pw_uid, group=pw.pw_gid, extra_groups=os.getgrouplist(owner, pw.pw_gid))
    owner_env = {"HOME": pw.pw_dir, "USER": owner, "LOGNAME": owner}

    def run(args: list[str], as_owner: bool = False, timeout: float = 120, cwd: Path | None = None) -> Result:
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
        extra = {}
        if as_owner and me != owner:
            env.update(owner_env)
            extra = as_user
        try:
            p = subprocess.run(list(args), cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout, **extra)
        except subprocess.TimeoutExpired:
            return Result(124, f"timed out after {timeout:g} s")
        except OSError as err:
            return Result(127, str(err))
        return Result(p.returncode, (p.stdout + p.stderr).strip())

    return run


def fetch_app_status(port: int) -> dict | None:
    """The running app's /api/status, or None if it isn't answering."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=5) as r:
            return json.load(r)
    except Exception:  # noqa: BLE001 - app down, starting, or old: treat as not busy
        return None


def _short(sha: str | None) -> str:
    return (sha or "?")[:7]


def _tail(text: str, n: int = 160) -> str:
    """Last line(s) of a command's output, short enough for a text."""
    text = " ".join(text.split())
    return text if len(text) <= n else "..." + text[-n:]


class Deployer:
    def __init__(self, repo: Path, settings: Settings, run: Runner, state_file: Path = STATE_FILE,
                 status: Callable[[int], dict | None] = fetch_app_status,
                 sleep: Callable[[float], None] = time.sleep, unit_dir: Path = UNIT_DIR,
                 env_file: Path | None = None, owner: str = ""):
        self.repo = repo
        self.s = settings
        self.run = run
        self.state_file = state_file
        self.status = status
        self.sleep = sleep
        self.unit_dir = unit_dir
        self.env_file = env_file or repo / ".env"
        self.owner = owner

    # ------------------------------------------------------------------ helpers

    def git(self, *args: str, timeout: float = 60) -> Result:
        return self.run(["git", "-C", str(self.repo), *args], as_owner=True, timeout=timeout)

    def git_ok(self, *args: str, what: str, timeout: float = 60) -> str:
        r = self.git(*args, timeout=timeout)
        if r.rc != 0:
            raise DeployError(f"{what} failed: {_tail(r.out)}")
        return r.out

    def load_state(self) -> dict:
        try:
            return json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return {}

    def save_state(self, state: dict) -> None:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(state, indent=1))
            tmp.replace(self.state_file)
        except OSError as err:
            log.warning("Can't write %s: %s", self.state_file, err)

    def text(self, message: str) -> None:
        """Text (and email) the alert numbers through the app's own --text."""
        log.info("Texting: %s", message)
        r = self.run([str(self.repo / ".venv/bin/python"), "-m", "garagecam", "--env", str(self.env_file),
                      "--text", message], as_owner=True, timeout=120, cwd=self.repo)
        if r.rc != 0:
            log.error("Text not sent: %s", _tail(r.out, 400))

    def busy(self) -> str | None:
        s = self.status(self.s.web_port)
        if not s:
            return None
        alarm = s.get("alarm") or {}
        if alarm.get("active"):
            return "an alarm is active"
        if alarm.get("siren_on") or alarm.get("siren_state") not in (None, "off"):
            return "the siren is on"
        return None

    # ------------------------------------------------------------------ steps

    def apply(self, changed: list[str]) -> None:
        """Bring packages and installed units in line with the files now checked out."""
        if PIP_FILES & set(changed):
            pip = str(self.repo / ".venv/bin/pip")
            for args, what in (([pip, "install", "-r", str(self.repo / "requirements.txt")], "pip install -r requirements.txt"),
                               ([pip, "install", "-e", str(self.repo), "--no-deps"], "pip install -e .")):
                r = self.run(args, as_owner=True, timeout=900, cwd=self.repo)
                if r.rc != 0:
                    raise DeployError(f"{what} failed: {_tail(r.out)}")
        if any(c.startswith("deploy/") for c in changed):
            self.install_units()

    def install_units(self) -> None:
        """Rewrite the units install.sh installed (only ones already installed)."""
        wrote = False
        for src in sorted((self.repo / "deploy").glob("*")):
            if src.suffix not in (".service", ".timer"):
                continue
            dest = self.unit_dir / src.name
            if not dest.exists():
                continue
            text = src.read_text().replace("__REPO__", str(self.repo)).replace("__USER__", self.owner)
            if dest.read_text() != text:
                dest.write_text(text)
                log.info("Updated %s", dest)
                wrote = True
        if wrote:
            r = self.run(["systemctl", "daemon-reload"])
            if r.rc != 0:
                raise DeployError(f"systemctl daemon-reload failed: {_tail(r.out)}")

    def smoke_test(self) -> None:
        r = self.run([str(self.repo / ".venv/bin/python"), "-c", SMOKE_TEST, str(self.env_file)],
                     as_owner=True, timeout=120, cwd=self.repo)
        if r.rc != 0:
            raise DeployError(f"the new code doesn't load: {_tail(r.out)}")

    def enabled_services(self) -> list[str]:
        out = []
        for unit in SERVICES:
            r = self.run(["systemctl", "is-enabled", unit])
            if r.rc == 0 and r.out.strip() == "enabled":
                out.append(unit)
        return out

    def show(self, unit: str) -> tuple[str, int]:
        r = self.run(["systemctl", "show", unit, "-p", "ActiveState", "-p", "NRestarts"])
        props = dict(line.split("=", 1) for line in r.out.splitlines() if "=" in line)
        try:
            restarts = int(props.get("NRestarts", "0") or 0)
        except ValueError:
            restarts = 0
        return props.get("ActiveState", "unknown"), restarts

    def restart_and_check(self) -> None:
        units = self.enabled_services()
        before = {}
        for unit in units:
            r = self.run(["systemctl", "restart", unit], timeout=60)
            if r.rc != 0:
                raise DeployError(f"{unit} didn't restart: {_tail(r.out)}")
            before[unit] = self.show(unit)[1]
        if not units:
            return
        self.sleep(self.s.settle_sec)
        for unit in units:
            state, restarts = self.show(unit)
            if state != "active" or restarts != before[unit]:
                r = self.run(["journalctl", "-u", unit, "-n", "5", "-o", "cat", "--no-pager"])
                why = f" Last log: {_tail(r.out)}" if r.rc == 0 and r.out else ""
                raise DeployError(f"{unit} isn't staying up ({state}, restarted "
                                  f"{restarts - before[unit]} times).{why}")

    # ------------------------------------------------------------------ main

    def run_once(self, retry: bool = False) -> str:
        """One check. Returns what happened, for logs and tests."""
        if not self.s.enabled:
            return "disabled"
        branch = self.s.branch
        r = self.git("ls-remote", "origin", f"refs/heads/{branch}", timeout=30)
        if r.rc != 0 or not r.out.strip():
            log.debug("Can't reach GitHub: %s", r.out)
            return "offline"
        remote = r.out.split()[0]
        head = self.git_ok("rev-parse", "HEAD", what="git rev-parse").strip()
        state = self.load_state()
        if remote == head:
            if state.get("failed"):
                state.pop("failed", None)
                self.save_state(state)
            return "up_to_date"
        if state.get("failed") == remote and not retry:
            return "skipped_failed"

        reason = self.busy()
        if reason:
            if state.get("postponed") != remote:
                log.info("New commit %s, but %s: waiting", _short(remote), reason)
                state["postponed"] = remote
                self.save_state(state)
            return "postponed"

        log.info("New commit on %s: %s (Pi has %s)", branch, _short(remote), _short(head))
        subject = ""
        try:
            self.git_ok("fetch", "--quiet", "origin", branch, what="git fetch", timeout=300)
            fetched = self.git_ok("rev-parse", "FETCH_HEAD", what="git rev-parse").strip()
            subject = self.git("log", "-1", "--format=%s", fetched).out.strip()
            dirty = self.git_ok("diff", "--name-only", "HEAD", what="git diff").split()
            if dirty:
                files = ", ".join(dirty[:5]) + (" ..." if len(dirty) > 5 else "")
                raise DeployError(f"files were edited on the Pi ({files}). "
                                  "Undo them with git checkout, or commit and push them from your PC")
            if self.git("merge-base", "--is-ancestor", "HEAD", fetched).rc != 0:
                raise DeployError(f"the Pi has commits that aren't on GitHub {branch} "
                                  "(or main was rewritten). Fix it by hand on the Pi")
        except DeployError as err:
            return self._failed(state, remote, head, subject, str(err), rolled_back=None)

        changed = self.git("diff", "--name-only", head, fetched).out.split()
        try:
            self.git_ok("merge", "--ff-only", "--quiet", fetched, what="git merge")
            self.apply(changed)
            self.smoke_test()
            self.restart_and_check()
        except DeployError as err:
            if not self.s.rollback:
                return self._failed(state, remote, head, subject, str(err), rolled_back=False)
            return self._failed(state, remote, head, subject, str(err), rolled_back=self._rollback(head, changed))

        state.pop("failed", None)
        state.pop("postponed", None)
        state.update(deployed=remote, deployed_at=time.time(), last_error=None)
        self.save_state(state)
        log.info("Deployed %s %s", _short(remote), subject)
        if self.s.text_level >= 2:
            self.text(f"Garage: updated to {_short(remote)} \"{subject}\". Running fine.")
        return "deployed"

    def _rollback(self, head: str, changed: list[str]) -> bool | str:
        """Back to the commit that was running. True if it's running again, else the error."""
        log.warning("Rolling back to %s", _short(head))
        try:
            self.git_ok("reset", "--hard", "--quiet", head, what="git reset")
            try:
                self.apply(changed)
            except DeployError as err:  # e.g. pip with no network: the old packages may still work
                log.warning("Rollback: %s; restarting anyway", err)
            self.restart_and_check()
            return True
        except DeployError as err:
            return str(err)

    def _failed(self, state: dict, remote: str, head: str, subject: str, error: str,
                rolled_back: bool | str | None) -> str:
        what = f"{_short(remote)} \"{subject}\"" if subject else _short(remote)
        msg = f"Garage: update to {what} FAILED: {error}."
        if rolled_back is True:
            msg += f" Rolled back to {_short(head)}; garagecam is running the old version."
            result = "rolled_back"
        elif rolled_back is None:
            msg += f" Nothing changed; still on {_short(head)}."
            result = "refused"
        elif rolled_back is False:
            msg += " Left on the new version (AUTODEPLOY_ROLLBACK=false). Check: journalctl -u garagecam -n 50"
            result = "failed"
        else:
            msg += f" Rollback to {_short(head)} ALSO failed: {rolled_back}. Check the Pi: journalctl -u garagecam -n 50"
            result = "failed"
        msg += " Push a new commit to try again."
        log.error(msg)
        state.update(failed=remote, last_error=msg, failed_at=time.time())
        state.pop("postponed", None)
        self.save_state(state)
        if self.s.text_level >= 1:
            self.text(msg)
        return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="garagecam.autodeploy")
    parser.add_argument("--repo", required=True, type=Path, help="the garagecam checkout on the Pi")
    parser.add_argument("--env-file", type=Path, help="settings file (default: REPO/.env)")
    parser.add_argument("--retry", action="store_true", help="try again even if this commit failed before")
    parser.add_argument("--status", action="store_true", help="print the last result and exit")
    args = parser.parse_args(argv)
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(levelname)s %(message)s")

    if args.status:
        try:
            print(STATE_FILE.read_text())
        except OSError:
            print("No deploy has run yet.")
        return 0
    repo = args.repo.resolve()
    env_file = args.env_file or repo / ".env"
    try:
        settings = Settings.from_env(read_env_file(env_file))
    except ValueError as err:
        log.error("Settings problem in %s: %s", env_file, err)
        return 2
    owner = pwd.getpwuid(repo.stat().st_uid).pw_name
    d = Deployer(repo, settings, make_runner(owner), env_file=env_file, owner=owner)
    result = d.run_once(retry=args.retry)
    return 1 if result in ("failed", "rolled_back", "refused") else 0


if __name__ == "__main__":
    sys.exit(main())
