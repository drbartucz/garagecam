import json
import subprocess
from pathlib import Path

import pytest

from garagecam.autodeploy import Deployer, Result, Settings, read_env_file


def sh(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def commit(repo, name, text, msg):
    path = Path(repo) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    sh(repo, "add", name)
    sh(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", msg)
    return sh(repo, "rev-parse", "HEAD")


@pytest.fixture
def setup(tmp_path):
    """A bare 'GitHub', John's PC clone, and the Pi's clone."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    pc = tmp_path / "pc"
    subprocess.run(["git", "clone", "-q", str(origin), str(pc)], check=True, capture_output=True)
    sh(pc, "checkout", "-q", "-b", "main")
    commit(pc, "src/garagecam/app.py", "v1\n", "first")
    commit(pc, "deploy/garagecam.service", "ExecStart=__REPO__ as __USER__\n", "unit")
    sh(pc, "push", "-q", "origin", "main")
    pi = tmp_path / "pi"
    subprocess.run(["git", "clone", "-q", str(origin), str(pi)], check=True, capture_output=True)
    return origin, pc, pi, tmp_path


class Fake:
    """Runs git for real; fakes systemctl, journalctl, pip, the smoke test and texts."""

    def __init__(self, enabled=("garagecam", "garagecam-netwatch")):
        self.calls = []
        self.texts = []
        self.enabled = set(enabled)
        self.smoke_fails_on = None  # file content that makes the smoke test fail
        self.crash_on = None  # app.py content that makes garagecam crash-loop
        self.pip_fails = False
        self.restarts = {}
        self.repo = None

    def __call__(self, args, as_owner=False, timeout=120, cwd=None):
        self.calls.append(list(args))
        if args[0] == "git":
            p = subprocess.run(args, capture_output=True, text=True)
            return Result(p.returncode, (p.stdout + p.stderr).strip())
        if args[0] == "systemctl":
            verb = args[1]
            if verb == "is-enabled":
                return Result(0, "enabled") if args[2] in self.enabled else Result(1, "disabled")
            if verb == "restart":
                self.restarts[args[2]] = self.restarts.get(args[2], 0)
                return Result(0, "")
            if verb == "show":
                unit = args[2]
                app = (self.repo / "src/garagecam/app.py").read_text()
                if unit == "garagecam" and self.crash_on and self.crash_on in app:
                    self.restarts[unit] = self.restarts.get(unit, 0) + 1
                    return Result(0, f"ActiveState=activating\nNRestarts={self.restarts[unit]}")
                return Result(0, f"ActiveState=active\nNRestarts={self.restarts.get(unit, 0)}")
            return Result(0, "")
        if args[0] == "journalctl":
            return Result(0, "Traceback: boom")
        if args[0].endswith("/pip"):
            return Result(1, "no network") if self.pip_fails else Result(0, "")
        if args[0].endswith("/python") and "-c" in args:
            app = (self.repo / "src/garagecam/app.py").read_text()
            if self.smoke_fails_on and self.smoke_fails_on in app:
                return Result(1, "SyntaxError: invalid syntax")
            return Result(0, "")
        if args[0].endswith("/python") and "--text" in args:
            self.texts.append(args[args.index("--text") + 1])
            return Result(0, "")
        raise AssertionError(f"unexpected command {args}")

    def ran(self, *prefix):
        return [c for c in self.calls if c[:len(prefix)] == list(prefix)]


def make(setup, fake=None, status=None, **settings):
    origin, pc, pi, tmp = setup
    fake = fake or Fake()
    fake.repo = pi
    units = tmp / "units"
    units.mkdir(exist_ok=True)
    d = Deployer(pi, Settings(settle_sec=5, **settings), fake, state_file=tmp / "state" / "state.json",
                 status=status or (lambda port: None), sleep=lambda s: None, unit_dir=units, owner="jbartucz")
    return d, fake


def push(setup, name, text, msg):
    origin, pc, pi, tmp = setup
    sha = commit(pc, name, text, msg)
    sh(pc, "push", "-q", "origin", "main")
    return sha


def test_nothing_new_does_nothing_but_ls_remote(setup):
    d, fake = make(setup)
    assert d.run_once() == "up_to_date"
    assert [c[3] for c in fake.ran("git")] == ["ls-remote", "rev-parse"]
    assert not fake.ran("systemctl", "restart") and not fake.texts


def test_new_commit_is_pulled_and_both_services_restarted(setup):
    d, fake = make(setup)
    sha = push(setup, "src/garagecam/app.py", "v2\n", "Better motion")
    assert d.run_once() == "deployed"
    pi = setup[2]
    assert sh(pi, "rev-parse", "HEAD") == sha
    assert (pi / "src/garagecam/app.py").read_text() == "v2\n"
    assert [c[2] for c in fake.ran("systemctl", "restart")] == ["garagecam", "garagecam-netwatch"]
    assert not fake.ran("/".join([str(pi), ".venv/bin/pip"]))  # no requirements change: no pip
    assert fake.texts == [f'Garage: updated to {sha[:7]} "Better motion". Running fine.']  # level 2 default
    assert d.run_once() == "up_to_date"


@pytest.mark.parametrize("level,texts_on_success,texts_on_failure", [(0, 0, 0), (1, 0, 1), (2, 1, 1)])
def test_text_level(setup, level, texts_on_success, texts_on_failure):
    fake = Fake()
    fake.smoke_fails_on = "broken"
    d, fake = make(setup, fake=fake, text_level=level)
    push(setup, "src/garagecam/app.py", "v2\n", "good")
    assert d.run_once() == "deployed"
    assert len(fake.texts) == texts_on_success
    push(setup, "src/garagecam/app.py", "broken\n", "bad")
    assert d.run_once() == "rolled_back"
    assert len(fake.texts) == texts_on_success + texts_on_failure


def test_netwatch_not_installed_only_garagecam_restarts(setup):
    d, fake = make(setup, fake=Fake(enabled=("garagecam",)))
    push(setup, "src/garagecam/app.py", "v2\n", "x")
    assert d.run_once() == "deployed"
    assert [c[2] for c in fake.ran("systemctl", "restart")] == ["garagecam"]


def test_requirements_change_runs_pip(setup):
    d, fake = make(setup)
    push(setup, "requirements.txt", "flask\n", "deps")
    assert d.run_once() == "deployed"
    pips = [c for c in fake.calls if c[0].endswith("/pip")]
    assert len(pips) == 2 and pips[0][1:3] == ["install", "-r"] and pips[1][1:3] == ["install", "-e"]


def test_changed_unit_is_rewritten_only_if_installed(setup):
    d, fake = make(setup)
    tmp = setup[3]
    (tmp / "units" / "garagecam.service").write_text("old\n")
    push(setup, "deploy/garagecam.service", "ExecStart=__REPO__/run as __USER__\n", "unit")
    push(setup, "deploy/garagecam-new.service", "new\n", "new unit")
    assert d.run_once() == "deployed"
    assert (tmp / "units" / "garagecam.service").read_text() == f"ExecStart={setup[2]}/run as jbartucz\n"
    assert not (tmp / "units" / "garagecam-new.service").exists()
    assert fake.ran("systemctl", "daemon-reload")


def test_code_that_wont_load_is_rolled_back_before_any_restart(setup):
    fake = Fake()
    fake.smoke_fails_on = "broken"
    d, fake = make(setup, fake=fake)
    pi = setup[2]
    old = sh(pi, "rev-parse", "HEAD")
    bad = push(setup, "src/garagecam/app.py", "broken\n", "Oops")
    assert d.run_once() == "rolled_back"
    assert sh(pi, "rev-parse", "HEAD") == old
    assert (pi / "src/garagecam/app.py").read_text() == "v1\n"
    assert len(fake.texts) == 1
    t = fake.texts[0]
    assert f'update to {bad[:7]} "Oops" FAILED: the new code doesn\'t load: SyntaxError' in t
    assert f"Rolled back to {old[:7]}" in t
    # Not tried (or texted) again every minute...
    assert d.run_once() == "skipped_failed"
    assert d.run_once() == "skipped_failed"
    assert len(fake.texts) == 1
    # ...until a fix is pushed.
    good = push(setup, "src/garagecam/app.py", "fixed\n", "Fix")
    assert d.run_once() == "deployed"
    assert sh(pi, "rev-parse", "HEAD") == good


def test_retry_tries_a_failed_commit_again(setup):
    fake = Fake()
    fake.pip_fails = True
    d, fake = make(setup, fake=fake)
    push(setup, "requirements.txt", "flask\n", "deps")
    assert d.run_once() == "rolled_back"
    assert "pip install -r requirements.txt failed: no network" in fake.texts[0]
    fake.pip_fails = False
    assert d.run_once() == "skipped_failed"
    assert d.run_once(retry=True) == "deployed"


def test_crash_loop_after_restart_rolls_back_and_restarts_old_version(setup):
    fake = Fake()
    fake.crash_on = "crashy"
    d, fake = make(setup, fake=fake)
    pi = setup[2]
    old = sh(pi, "rev-parse", "HEAD")
    push(setup, "src/garagecam/app.py", "crashy\n", "Crash")
    assert d.run_once() == "rolled_back"
    assert sh(pi, "rev-parse", "HEAD") == old
    assert "garagecam isn't staying up" in fake.texts[0]
    assert "Traceback: boom" in fake.texts[0]
    # restarted with the new code, then again with the old
    assert [c[2] for c in fake.ran("systemctl", "restart")].count("garagecam") == 2


def test_rollback_off_leaves_new_version(setup):
    fake = Fake()
    fake.crash_on = "crashy"
    d, fake = make(setup, fake=fake, rollback=False)
    new = push(setup, "src/garagecam/app.py", "crashy\n", "Crash")
    assert d.run_once() == "failed"
    assert sh(setup[2], "rev-parse", "HEAD") == new
    assert "Left on the new version" in fake.texts[0]


def test_rollback_that_also_fails_says_so(setup):
    fake = Fake()
    fake.crash_on = "v"  # both v1 and v2 crash
    d, fake = make(setup, fake=fake)
    push(setup, "src/garagecam/app.py", "v2\n", "x")
    assert d.run_once() == "failed"
    assert "ALSO failed" in fake.texts[0]


def test_waits_while_alarm_is_active_or_siren_on(setup):
    status = {"alarm": {"active": True, "siren_on": False, "siren_state": "off"}}
    d, fake = make(setup, status=lambda port: status)
    push(setup, "src/garagecam/app.py", "v2\n", "x")
    assert d.run_once() == "postponed"
    assert d.run_once() == "postponed"
    status["alarm"] = {"active": False, "siren_on": True, "siren_state": "on"}
    assert d.run_once() == "postponed"
    status["alarm"] = {"active": False, "siren_on": False, "siren_state": "uncertain"}
    assert d.run_once() == "postponed"
    assert not fake.ran("systemctl", "restart") and not fake.texts
    status["alarm"] = {"active": False, "siren_on": False, "siren_state": "off"}
    assert d.run_once() == "deployed"


def test_edits_on_the_pi_are_never_thrown_away(setup):
    d, fake = make(setup)
    pi = setup[2]
    (pi / "src/garagecam/app.py").write_text("edited on pi\n")
    push(setup, "src/garagecam/app.py", "v2\n", "x")
    assert d.run_once() == "refused"
    assert (pi / "src/garagecam/app.py").read_text() == "edited on pi\n"
    assert "files were edited on the Pi (src/garagecam/app.py)" in fake.texts[0]
    assert "Nothing changed" in fake.texts[0]
    assert not fake.ran("systemctl", "restart")


def test_untracked_files_like_env_dont_block(setup):
    d, fake = make(setup)
    (setup[2] / ".env").write_text("SECRET=1\n")
    push(setup, "src/garagecam/app.py", "v2\n", "x")
    assert d.run_once() == "deployed"
    assert (setup[2] / ".env").read_text() == "SECRET=1\n"


def test_commits_only_on_the_pi_block_deploy(setup):
    d, fake = make(setup)
    pi = setup[2]
    local = commit(pi, "notes.txt", "pi\n", "local")
    push(setup, "src/garagecam/app.py", "v2\n", "x")
    assert d.run_once() == "refused"
    assert sh(pi, "rev-parse", "HEAD") == local
    assert "commits that aren't on GitHub" in fake.texts[0]


def test_github_unreachable_is_quiet(setup):
    d, fake = make(setup)
    sh(setup[2], "remote", "set-url", "origin", str(setup[3] / "nope.git"))
    assert d.run_once() == "offline"
    assert not fake.texts


def test_disabled(setup):
    d, fake = make(setup, enabled=False)
    assert d.run_once() == "disabled"
    assert fake.calls == []


def test_state_file_records_result(setup):
    d, fake = make(setup)
    sha = push(setup, "src/garagecam/app.py", "v2\n", "x")
    d.run_once()
    state = json.loads((setup[3] / "state" / "state.json").read_text())
    assert state["deployed"] == sha and state["last_error"] is None


def test_settings_from_env(tmp_path):
    f = tmp_path / ".env"
    f.write_text("AUTODEPLOY_ENABLED=false\nAUTODEPLOY_BRANCH=dev\nAUTODEPLOY_ROLLBACK=no\n"
                 "AUTODEPLOY_TEXT_LEVEL=1\nAUTODEPLOY_SETTLE_SEC=45\nWEB_PORT=9000\n")
    s = Settings.from_env(read_env_file(f))
    assert (s.enabled, s.branch, s.rollback, s.text_level, s.settle_sec, s.web_port) == \
        (False, "dev", False, 1, 45.0, 9000)
    d = Settings.from_env({})
    assert (d.enabled, d.branch, d.rollback, d.text_level, d.settle_sec) == (True, "main", True, 2, 30.0)


@pytest.mark.parametrize("env", [{"AUTODEPLOY_BRANCH": "-x"}, {"AUTODEPLOY_BRANCH": "a..b"},
                                 {"AUTODEPLOY_SETTLE_SEC": "1"}, {"AUTODEPLOY_TEXT_LEVEL": "3"},
                                 {"AUTODEPLOY_TEXT_LEVEL": "yes"}])
def test_bad_settings_refused(env):
    with pytest.raises(ValueError):
        Settings.from_env(env)


def test_deploy_units_are_well_formed():
    root = Path(__file__).resolve().parents[1] / "deploy"
    svc = (root / "garagecam-deploy.service").read_text()
    assert "Type=oneshot" in svc and "-m garagecam.autodeploy --repo __REPO__" in svc
    timer = (root / "garagecam-deploy.timer").read_text()
    assert "OnUnitInactiveSec=1min" in timer and "WantedBy=timers.target" in timer


def test_real_runner_runs_as_the_owner_without_runuser(tmp_path, monkeypatch):
    import os
    import pwd as pwdmod
    import garagecam.autodeploy as ad
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(kw, cmd=cmd)
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(ad.subprocess, "run", fake_run)
    me = pwdmod.getpwuid(os.getuid()).pw_name
    other = next((p for p in pwdmod.getpwall() if p.pw_name != me), None)
    if other is None:
        pytest.skip("needs a second user")
    run = ad.make_runner(other.pw_name)
    assert run(["git", "status"], as_owner=True).out == "ok"
    assert seen["cmd"] == ["git", "status"]  # no runuser/su in front
    assert seen["user"] == other.pw_uid and seen["group"] == other.pw_gid
    assert seen["env"]["HOME"] == other.pw_dir and seen["env"]["GIT_TERMINAL_PROMPT"] == "0"
    seen.clear()
    run(["systemctl", "restart", "garagecam"])  # root commands stay root
    assert seen["cmd"] == ["systemctl", "restart", "garagecam"] and "user" not in seen
