import pytest

from garagecam.config import Config, ConfigError, parse_phone_numbers

BASE = {
    "TWILIO_ACCOUNT_SID": "AC123", "TWILIO_AUTH_TOKEN": "tok", "TWILIO_FROM_NUMBER": "+16125550000",
    "ALERT_PHONE_NUMBERS": "+16125551111, +1 (612) 555-2222;+16125551111",
}


def test_phone_list():
    assert parse_phone_numbers(BASE["ALERT_PHONE_NUMBERS"]) == ["+16125551111", "+16125552222"]
    with pytest.raises(ConfigError):
        parse_phone_numbers("6125551111")


def test_defaults():
    cfg = Config.from_env(BASE)
    assert cfg.high_temp_f == 150 and cfg.rise_rate_f_per_min == 15
    assert cfg.call_numbers == cfg.alert_numbers
    assert cfg.timezone == "America/Chicago" and cfg.daily_check_time == "12:00"
    assert cfg.retention_days == 30 and cfg.low_temp_f is None


def test_missing_twilio():
    with pytest.raises(ConfigError):
        Config.from_env({"ALERT_PHONE_NUMBERS": "+16125551111"})


def test_simulate_needs_nothing():
    cfg = Config.from_env({"SIMULATE": "true"})
    assert cfg.dry_run and cfg.camera == "sim" and cfg.temp_sensor == "sim"


def test_public_url_needs_secret():
    with pytest.raises(ConfigError):
        Config.from_env({**BASE, "PUBLIC_BASE_URL": "https://garagecam.bartucz.com"})
