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


@pytest.mark.parametrize("key,value", [
    ("DAILY_CHECK_TIME", "25:00"), ("DAILY_CHECK_TIME", "12:60"), ("DAILY_CHECK_TIME", "noon"),
    ("TEMP_POLL_SEC", "0"), ("SIREN_MAX_SEC", "nan"), ("SIREN_MAX_SEC", "inf"), ("SIREN_MAX_SEC", "-5"),
    ("HEALTHCHECK_INTERVAL_SEC", "0"), ("CALL_REPEAT_MIN", "0"), ("CALL_MAX_ROUNDS", "0"),
    ("TIMEZONE", "America/Chicgo"),
])
def test_bad_settings_rejected(key, value):
    with pytest.raises(ConfigError, match=key):
        Config.from_env({**BASE, key: value})


def test_edge_times_ok():
    assert Config.from_env({**BASE, "DAILY_CHECK_TIME": "23:59"}).daily_check_time == "23:59"
    assert Config.from_env({**BASE, "DAILY_CHECK_TIME": "0:00"}).daily_check_time == "0:00"
