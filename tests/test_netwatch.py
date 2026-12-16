import json
import subprocess
import time

import pytest

import garagecam.netwatch as nw
from garagecam.app import GarageCam
from garagecam.checks import _network
from garagecam.netwatch import NetWatch, Probe, Settings, Watch, read_env_file
from test_health import capture_texts, sim_cfg


# --------------------------------------------------------------------------- decision logic


def test_switches_to_wifi_after_three_misses_in_a_row():
    w = Watch(fails=3, recover_checks=4)
    assert w.step(False, False) is None
    assert w.step(False, False) is None
    assert w.step(True, False) is None  # one success resets the count
    assert w.step(False, False) is None
    assert w.step(False, False) is None
    assert w.step(False, False) == "wifi_on"
    assert w.mode == "wifi"
    assert w.step(False, True) is None  # stays on WiFi, no repeat


def test_back_to_wired_only_after_it_works_for_the_whole_recover_time():
    w = Watch(fails=1, recover_checks=4)
    assert w.step(False, False) == "wifi_on"
    for _ in range(3):
        assert w.step(True, True) is None
    assert w.step(False, True) is None  # a miss restarts the 2 minutes
    for _ in range(3):
        assert w.step(True, True) is None
    assert w.step(True, True) == "wifi_off"
    assert w.mode == "wired"


def test_wifi_turned_off_by_hand_during_an_outage_comes_back_on():
    w = Watch(fails=1, recover_checks=4)
    w.step(False, False)
    assert w.step(False, False) == "wifi_on"


def test_wifi_left_on_by_a_reboot_is_turned_off_once_wired_works():
    w = Watch(fails=3, recover_checks=2)
    assert w.step(True, True) is None
    assert w.step(True, True) == "wifi_off"
    assert w.mode == "wired"
    assert w.step(True, False) is None


def test_time_of_switch_is_kept():
    now = [100.0]
    w = Watch(fails=1, recover_checks=1, clock=lambda: now[0])
    now[0] = 200.0
    w.step(False, False)
    assert w.since == 200.0
    now[0] = 300.0
    w.step(True, True)
    assert w.since == 300.0


# --------------------------------------------------------------------------- settings


def test_env_file_parsing(tmp_path):
    f = tmp_path / ".env"
    f.write_text("# comment\nNETWATCH_INTERFACE=eth1\nexport NETWATCH_FAILS=5  # five\n"
                 'NETWATCH_WIFI_CONNECTION="House WiFi"\nSMTP_PASSWORD=a#b\nJUNK\n')
    env = read_env_file(f)
    assert env["NETWATCH_INTERFACE"] == "eth1"
    assert env["NETWATCH_FAILS"] == "5"
    assert env["NETWATCH_WIFI_CONNECTION"] == "House WiFi"
    s = Settings.from_env(env)
    assert (s.interface, s.fails, s.wifi_connection) == ("eth1", 5, "House WiFi")
    assert s.hosts == ["1.1.1.1", "8.8.8.8"]
    assert read_env_file(tmp_path / "missing") == {}


@pytest.mark.parametrize("key,value", [("NETWATCH_INTERVAL_SEC", "1"), ("NETWATCH_FAILS", "0"),
                                       ("NETWATCH_INTERFACE", "eth0; rm -rf /"),
                                       ("NETWATCH_HOSTS", "1.1.1.1,-f")])
def test_bad_settings_are_refused(key, value):
    with pytest.raises(ValueError):
        Settings.from_env({key: value})


def test_disabled_exits_without_watching(tmp_path):
    f = tmp_path / ".env"
    f.write_text("NETWATCH_ENABLED=false\n")
    assert nw.main(["--env-file", str(f), "--state-file", str(tmp_path / "s.json")]) == 0
    assert not (tmp_path / "s.json").exists()


# --------------------------------------------------------------------------- probing


def test_router_answering_counts_as_wired_working(monkeypatch):
    pinged = []
    monkeypatch.setattr(nw, "gateway", lambda i: "192.168.1.1")
    monkeypatch.setattr(nw, "ping", lambda i, h: pinged.append((i, h)) or h == "192.168.1.1")
    ok, detail = Probe(Settings()).wired_ok()
    assert ok and "192.168.1.1" in detail
    assert pinged == [("eth0", "192.168.1.1")]


def test_internet_answering_without_router_counts_and_last_router_is_remembered(monkeypatch):
    gws = iter(["10.0.0.1", None])
    monkeypatch.setattr(nw, "gateway", lambda i: next(gws))
    pinged = []
    monkeypatch.setattr(nw, "ping", lambda i, h: pinged.append(h) or False)
    p = Probe(Settings())
    assert p.wired_ok()[0] is False
    pinged.clear()
    ok, detail = p.wired_ok()  # eth0 lost its route: still try the old router
    assert not ok and pinged == ["10.0.0.1", "1.1.1.1", "8.8.8.8"]
    assert "no answer over eth0" in detail


class FakeSystem:
    """Stands in for ip, ping and nmcli."""

    def __init__(self):
        self.wired = True
        self.radio = False
        self.joined = True
        self.cmds = []

    def run(self, cmd, timeout=20):
        self.cmds.append(cmd)
        out, rc = "", 0
        if cmd[:2] == ["ip", "-4"] and cmd[2] == "route":
            out = "default via 192.168.1.1 dev eth0 proto dhcp metric 100\n" if self.wired else ""
        elif cmd[:2] == ["ip", "-4"]:
            out = "inet 192.168.1.50/24" if self.wired else ""
        elif cmd[0] == "ping":
            rc = 0 if self.wired else 1
        elif cmd == ["nmcli", "radio", "wifi"]:
            out = "enabled\n" if self.radio else "disabled\n"
        elif cmd[:3] == ["nmcli", "radio", "wifi"]:
            self.radio = cmd[3] == "on"
        elif cmd[:4] == ["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION"]:
            state = "connected:House\\:WiFi" if self.radio and self.joined else "disconnected:"
            out = f"eth0:ethernet:connected:netplan-eth0\nwlan0:wifi:{state}\n"
        elif cmd[:4] == ["nmcli", "-t", "-f", "IN-USE,SIGNAL"]:
            out = " :40\n*:71\n"
        return subprocess.CompletedProcess(cmd, rc, out, "")


def test_service_switches_writes_state_and_switches_back(tmp_path, monkeypatch):
    sysm = FakeSystem()
    monkeypatch.setattr(nw, "run", sysm.run)
    state_file = tmp_path / "net" / "state.json"
    w = NetWatch(Settings(interval_sec=30, fails=3, recover_sec=60), state_file)
    st = w.tick()
    assert st["mode"] == "wired" and st["wifi_radio"] is False
    sysm.wired = False
    w.tick(), w.tick()
    assert ["nmcli", "radio", "wifi", "on"] not in sysm.cmds
    st = w.tick()
    assert ["nmcli", "radio", "wifi", "on"] in sysm.cmds
    assert st["mode"] == "wifi" and st["wifi_connection"] == "House:WiFi" and st["wifi_signal"] == 71
    saved = json.loads(state_file.read_text())
    assert saved["mode"] == "wifi"
    sysm.wired = True
    assert w.tick()["mode"] == "wifi"
    st = w.tick()
    assert st["mode"] == "wired" and sysm.radio is False
    assert ["nmcli", "radio", "wifi", "off"] in sysm.cmds


def test_on_wifi_but_not_joined_asks_networkmanager_to_connect(tmp_path, monkeypatch):
    sysm = FakeSystem()
    sysm.wired, sysm.joined = False, False
    monkeypatch.setattr(nw, "run", sysm.run)
    w = NetWatch(Settings(fails=1), tmp_path / "s.json")
    w._last_wifi_kick = 0
    monkeypatch.setattr(w, "wifi_on", lambda: setattr(sysm, "radio", True))
    st = w.tick()
    assert st["mode"] == "wifi" and st["wifi_connection"] is None
    assert ["nmcli", "device", "connect", "wlan0"] in sysm.cmds
    assert ["nmcli", "device", "connect", "eth0"] in sysm.cmds  # eth0 had no address


def test_named_wifi_profile_is_used(tmp_path, monkeypatch):
    sysm = FakeSystem()
    monkeypatch.setattr(nw, "run", sysm.run)
    w = NetWatch(Settings(wifi_connection="preconfigured"), tmp_path / "s.json")
    w.connect_wifi()
    assert sysm.cmds[-1] == ["nmcli", "connection", "up", "id", "preconfigured"]


def test_status_option(tmp_path, capsys):
    f = tmp_path / "s.json"
    assert nw.main(["--status", "--state-file", str(f)]) == 1
    f.write_text(json.dumps({"mode": "wired", "updated": time.time()}))
    assert nw.main(["--status", "--state-file", str(f)]) == 0
    assert '"mode": "wired"' in capsys.readouterr().out


# --------------------------------------------------------------------------- the app's side


def net_app(tmp_path):
    state_file = tmp_path / "net.json"
    cfg = sim_cfg(tmp_path, NETWORK_STATE_FILE=str(state_file))
    gc = GarageCam(cfg)
    gc.watch_network = True  # off in SIMULATE; turn on for the test
    gc.health.add("network", "Wired network (UniFi bridge)")
    return gc, state_file


def write(state_file, **st):
    st.setdefault("updated", time.time())
    st.setdefault("interval_sec", 30)
    state_file.write_text(json.dumps(st))


def test_simulate_does_not_watch_the_network(tmp_path):
    gc = GarageCam(sim_cfg(tmp_path))
    try:
        assert not gc.watch_network and "network" not in gc.health.parts
    finally:
        gc.stop()


def test_wifi_backup_texts_once_and_again_when_wired_is_back(tmp_path):
    gc, f = net_app(tmp_path)
    try:
        sent = capture_texts(gc)
        write(f, mode="wired")
        gc._check_network(time.time())
        gc.flush_health()
        assert sent == []
        write(f, mode="wifi", wifi_connection="House", wifi_signal=64)
        gc._check_network(time.time())
        gc.flush_health()
        gc._check_network(time.time())
        gc.flush_health()
        assert len(sent) == 1
        assert "Wired network (UniFi bridge)" in sent[0] and "using the WiFi backup" in sent[0]
        assert "Network: WiFi backup (signal 64%)." in gc.daily_text(gc.status())
        write(f, mode="wired")
        gc._check_network(time.time())
        gc.flush_health()
        assert len(sent) == 2 and "Working again: Wired network (UniFi bridge)" in sent[1]
        assert "Network: wired." in gc.daily_text(gc.status())
    finally:
        gc.stop()


def test_missing_or_stale_watchdog_is_reported(tmp_path):
    gc, f = net_app(tmp_path)
    try:
        gc._check_network(gc.started + 10)  # just started: give the watchdog time
        assert gc.health.is_ok("network")
        gc._check_network(gc.started + 400)
        assert "isn't running" in gc.health.parts["network"].reason
        write(f, mode="wired", updated=time.time() - 1000)
        gc._check_network(time.time())
        assert "stopped updating" in gc.health.parts["network"].reason
        write(f, mode="wifi", wifi_connection=None)
        gc._check_network(time.time())
        assert "hasn't connected" in gc.health.parts["network"].reason
        assert "Network: wired down, WiFi backup not connected." in gc.daily_text(gc.status())
    finally:
        gc.stop()


def test_check_config_network_line(tmp_path):
    cfg = sim_cfg(tmp_path, NETWORK_STATE_FILE=str(tmp_path / "n.json"))
    with pytest.raises(RuntimeError, match="isn't running"):
        _network(cfg)
    write(tmp_path / "n.json", mode="wired", detail="192.168.1.1 answered over eth0")
    assert _network(cfg) == "wired (192.168.1.1 answered over eth0)"
    write(tmp_path / "n.json", mode="wifi", wifi_connection="House")
    with pytest.raises(RuntimeError, match="on the WiFi backup"):
        _network(cfg)


def test_health_text_that_cant_be_sent_is_retried_with_current_reasons(tmp_path, monkeypatch):
    gc, f = net_app(tmp_path)
    try:
        now = [time.time()]
        monkeypatch.setattr("garagecam.app.time.time", lambda: now[0])
        sent, up = [], [False]

        def text(body, picture=None, numbers=None, accepted=None, email=True):
            if not up[0]:
                gc._texts_result(0, 1, OSError("Failed to resolve 'api.twilio.com' (name resolution)"))
                return 0
            sent.append(body)
            gc._texts_result(1, 1, None)
            return 1

        gc.notifier.text = text
        write(f, mode="wifi", wifi_connection=None, updated=now[0])
        gc._check_network(now[0])
        gc.flush_health()  # no network yet: nothing goes out
        assert sent == [] and not gc.health.is_ok("texts")
        assert gc.health.parts["texts"].reason == "can't reach Twilio: no internet connection"
        write(f, mode="wifi", wifi_connection="SSJB", updated=now[0])
        gc._check_network(now[0])
        up[0] = True
        now[0] += 30
        gc.flush_health()  # waits for the retry time
        assert sent == []
        now[0] += 31
        gc.flush_health()
        assert len(sent) == 1 and "using the WiFi backup" in sent[0] and "hasn't connected" not in sent[0]
        now[0] += 3600
        gc.flush_health()  # no "Working again: Twilio texts" after a text got through
        assert len(sent) == 1
    finally:
        gc.stop()


def test_health_unsend_puts_changes_back():
    from garagecam.health import Health
    h = Health(min_gap_sec=900, clock=lambda: 1000.0)
    h.add("network", "Wired network")
    h.fail("network", "down")
    body, marked = h.pending(str)
    assert "Wired network" in body and h.pending(str) is None
    h.unsend(marked)
    assert "Wired network" in h.pending(str)[0]
