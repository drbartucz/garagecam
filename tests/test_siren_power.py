"""Siren feedback wire: the Pi reads whether the siren really has 12 V."""

import pytest

import garagecam.checks as checks_mod
from garagecam.app import GarageCam
from garagecam.config import Config, ConfigError
from garagecam.gpio import NO_POWER, STUCK_ON, Siren, SirenPower


class FakePin:
    value = 0


def make(settle=1.0):
    siren = Siren(True, 27, True, 300, simulate=True)
    power = SirenPower(siren, 22, True, settle, simulate=False)
    power._dev = FakePin()
    return siren, power


def run(power, start, end, step=0.2):
    """check() every step seconds from start to end; the results that weren't None."""
    out, t = [], start
    while t <= end + 1e-9:
        r = power.check(t)
        if r is not None:
            out.append(r)
        t += step
    return out


def test_wire_agreeing_with_the_relay_is_ok():
    siren, power = make()
    assert run(power, 0, 2) == [(True, "")]  # first settled reading marks it working
    siren.on(10)
    power._dev.value = 1
    assert run(power, 2, 5) == []  # no change, no new report
    siren.off()
    power._dev.value = 0
    assert run(power, 5, 8) == []
    siren.close()


def test_on_without_power_is_a_fault_until_power_shows_up():
    siren, power = make()
    run(power, 0, 2)
    siren.on(10)  # relay took ON, but the wire stays low: no 12 V at the siren
    results = run(power, 2, 4)
    assert results == [(False, results[0][1])] and "no 12 V" in results[0][1]
    assert power.fault == NO_POWER
    siren.off()
    assert run(power, 4, 10) == []  # silent while off proves nothing: fault stays
    assert power.fault == NO_POWER
    siren.test(3)
    power._dev.value = 1  # adapter plugged back in: the test beep gets power
    assert run(power, 10, 12) == [(True, "")]
    siren.close()


def test_power_while_off_is_a_stuck_relay():
    siren, power = make()
    run(power, 0, 2)
    power._dev.value = 1
    results = run(power, 2, 4)
    assert len(results) == 1 and not results[0][0] and "stuck ON" in results[0][1]
    assert power.fault == STUCK_ON
    power._dev.value = 0
    assert run(power, 4, 6) == [(True, "")]
    siren.close()


def test_a_short_mismatch_while_the_relay_switches_is_ignored():
    siren, power = make(settle=1.0)
    run(power, 0, 2)
    siren.on(10)
    assert power.check(2.0) is None  # relay hasn't closed yet
    power._dev.value = 1
    assert run(power, 2.2, 5) == []
    siren.off()
    assert power.check(5.0) is None  # still powered for a moment after OFF
    power._dev.value = 0
    assert run(power, 5.2, 8) == []
    siren.close()


def test_no_verdict_while_a_refused_off_is_retried():
    siren, power = make()
    run(power, 0, 2)
    siren.off_failed = True  # state "uncertain"
    power._dev.value = 1
    assert run(power, 2, 6) == []
    siren.off_failed = False
    siren.close()


def test_simulated_wire_follows_the_siren():
    siren = Siren(True, 27, True, 300, simulate=True)
    power = SirenPower(siren, 22, True, 1.0, simulate=True)
    assert power.working and power.powered is False
    siren.on(5)
    assert power.powered is True
    siren.close()


def env(**extra):
    e = {"SIMULATE": "true", "ALERT_PHONE_NUMBERS": "+16125551111"}
    e.update(extra)
    return e


def test_feedback_settings():
    cfg = Config.from_env(env())
    assert cfg.siren_feedback_gpio is None and cfg.siren_feedback_active_high and cfg.siren_feedback_sec == 1.0
    cfg = Config.from_env(env(SIREN_FEEDBACK_GPIO="22", SIREN_FEEDBACK_ACTIVE_HIGH="false",
                              SIREN_FEEDBACK_SEC="0.5"))
    assert (cfg.siren_feedback_gpio, cfg.siren_feedback_active_high, cfg.siren_feedback_sec) == (22, False, 0.5)
    for bad, words in (("27", "SIREN_GPIO"), ("17", "PIR_GPIO"), ("3", "temperature sensor"), ("40", "0 to 27")):
        with pytest.raises(ConfigError, match=words):
            Config.from_env(env(SIREN_FEEDBACK_GPIO=bad))
    with pytest.raises(ConfigError, match="SIREN_FEEDBACK_SEC"):
        Config.from_env(env(SIREN_FEEDBACK_GPIO="22", SIREN_FEEDBACK_SEC="0"))
    # PIR pin is free when the PIR isn't used
    assert Config.from_env(env(SIREN_FEEDBACK_GPIO="17", MOTION_SOURCE="camera")).siren_feedback_gpio == 17


def test_app_reports_a_stuck_relay(tmp_path, monkeypatch):
    cfg = Config.from_env(env(DATA_DIR=str(tmp_path), TEMP_POLL_SEC="0.02", HEALTH_TEXT_GAP_MIN="0",
                              SIREN_FEEDBACK_GPIO="22", SIREN_FEEDBACK_SEC="0.2"))
    gc = GarageCam(cfg)
    sent = []
    gc.notifier.text = lambda body, picture=None, **k: sent.append(body) or 1
    stuck = {"on": False}
    real = SirenPower.powered.fget
    monkeypatch.setattr(SirenPower, "powered", property(lambda self: True if stuck["on"] else real(self)))
    try:
        assert "siren_power" in gc.health.parts
        gc.start()
        import time
        end = time.time() + 3
        stuck["on"] = True
        while time.time() < end and gc.health.is_ok("siren_power"):
            time.sleep(0.05)
        assert not gc.health.is_ok("siren_power")
        gc.flush_health()
        assert any("Siren power (feedback wire)" in b and "stuck ON" in b for b in sent)
    finally:
        gc.stop()


def test_check_config_catches_a_stuck_relay(tmp_path, monkeypatch):
    cfg = Config.from_env(env(DATA_DIR=str(tmp_path), SIREN_FEEDBACK_GPIO="22"))
    assert "no power with the relay off" in checks_mod._siren_power(cfg)
    monkeypatch.setattr(SirenPower, "powered", property(lambda self: True))
    with pytest.raises(RuntimeError, match="stuck ON"):
        checks_mod._siren_power(cfg)


def test_supply_wire_reports_a_missing_adapter_and_its_return():
    from garagecam.gpio import SupplyPower
    supply = SupplyPower(23, True, 1.0, simulate=False)
    supply._dev = FakePin()
    supply._dev.value = 1
    assert run(supply, 0, 2) == [(True, "")]
    supply._dev.value = 0
    assert supply.check(2.2) is None  # a blip shorter than settle_sec is ignored
    supply._dev.value = 1
    assert run(supply, 2.4, 4) == []
    supply._dev.value = 0
    results = run(supply, 4, 6)
    assert len(results) == 1 and not results[0][0] and "adapter" in results[0][1]
    supply._dev.value = 1
    assert run(supply, 6, 8) == [(True, "")]


def test_supply_settings_and_check_config(tmp_path, monkeypatch):
    from garagecam.gpio import SupplyPower
    with pytest.raises(ConfigError, match="SIREN_SUPPLY_GPIO can't be the same pin as SIREN_FEEDBACK_GPIO"):
        Config.from_env(env(SIREN_FEEDBACK_GPIO="22", SIREN_SUPPLY_GPIO="22"))
    cfg = Config.from_env(env(DATA_DIR=str(tmp_path), SIREN_FEEDBACK_GPIO="22", SIREN_SUPPLY_GPIO="23"))
    assert cfg.siren_supply_gpio == 23
    assert "12 V from the adapter" in checks_mod._siren_supply(cfg)
    monkeypatch.setattr(SupplyPower, "powered", property(lambda self: False))
    with pytest.raises(RuntimeError, match="plugged in"):
        checks_mod._siren_supply(cfg)


def test_app_texts_when_the_adapter_is_unplugged(tmp_path, monkeypatch):
    import time
    from garagecam.gpio import SupplyPower
    cfg = Config.from_env(env(DATA_DIR=str(tmp_path), TEMP_POLL_SEC="0.02", HEALTH_TEXT_GAP_MIN="0",
                              SIREN_SUPPLY_GPIO="23", SIREN_FEEDBACK_SEC="0.2"))
    gc = GarageCam(cfg)
    sent = []
    gc.notifier.text = lambda body, picture=None, **k: sent.append(body) or 1
    plugged = {"in": True}
    monkeypatch.setattr(SupplyPower, "powered", property(lambda self: plugged["in"]))
    try:
        assert "siren_supply" in gc.health.parts and "siren_power" not in gc.health.parts
        gc.start()
        plugged["in"] = False
        end = time.time() + 3
        while time.time() < end and gc.health.is_ok("siren_supply"):
            time.sleep(0.05)
        assert not gc.health.is_ok("siren_supply")
        gc.flush_health()
        assert any("Siren 12 V adapter" in b and "plugged in" in b for b in sent)
    finally:
        gc.stop()
