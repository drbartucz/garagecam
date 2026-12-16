"""Settings, read from environment variables (usually loaded from .env).

Every setting has a default except the Twilio credentials and phone numbers.
A setting left blank (NAME=) uses its default too; Config.blank_defaults lists
them with the default used, and the app emails that list as a warning (once per
change). See .env.example for a commented list.
"""

from __future__ import annotations

import os
import math
import re
from zoneinfo import ZoneInfo
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

E164 = re.compile(r"^\+[1-9]\d{6,14}$")
EMAIL = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")


class ConfigError(ValueError):
    pass


# .env names whose Config field isn't simply the lower-case name
FIELD_FOR = {"ALERT_PHONE_NUMBERS": "alert_numbers", "CALL_PHONE_NUMBERS": "call_numbers"}
# How a blank default reads in the warning, by setting
BLANK_MEANS = {"LOW_TEMP_F": "off", "TEMP_I2C_ADDRESS": "auto", "SIREN_FEEDBACK_GPIO": "none",
               "SIREN_SUPPLY_GPIO": "none", "HEALTHCHECK_URL": "off", "PUBLIC_BASE_URL": "off",
               "EMAIL_FROM": "SMTP_USER", "SMTP_HOST": "off (no email)", "ALERT_EMAILS": "off (no email)",
               "CALL_PHONE_NUMBERS": "same as ALERT_PHONE_NUMBERS",
               "R2_ACCOUNT_ID": "off (no off-site backup)", "R2_ACCESS_KEY_ID": "none",
               "R2_SECRET_ACCESS_KEY": "none"}


def _shown(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, list):
        return ",".join(value)
    return str(value)


def _blank_default(name: str, value) -> str:
    """The default a blank setting fell back to, as text for the warning."""
    if name == "CALL_PHONE_NUMBERS":  # don't spell out the numbers
        return BLANK_MEANS[name]
    if name in BLANK_MEANS and value in (None, "", []):
        return BLANK_MEANS[name]
    if value is None or value == "" or value == []:
        return "blank"
    return _shown(value)


def other_service_blank_defaults(env: Mapping[str, str]) -> dict[str, str]:
    """NETWATCH_* and AUTODEPLOY_* settings (read by their own services) that are blank."""
    from . import autodeploy, netwatch  # both stdlib only
    found = {}
    for prefix, defaults in (("NETWATCH_", netwatch.Settings()), ("AUTODEPLOY_", autodeploy.Settings())):
        for name, value in env.items():
            if not name.startswith(prefix) or (value or "").strip():
                continue
            attr = name[len(prefix):].lower()
            if hasattr(defaults, attr):
                found[name] = _blank_default(name, getattr(defaults, attr))
    if "NETWATCH_WIFI_CONNECTION" in found:
        found["NETWATCH_WIFI_CONNECTION"] = "NetworkManager picks"
    return found


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _float(value: str | None, default: float | None) -> float | None:
    if value is None or value.strip() == "":
        return default
    return float(value)


def _int(value: str | None, default: int | None) -> int | None:
    if value is None or value.strip() == "":
        return default
    return int(value, 0)  # base 0 allows 0x76 for I2C addresses


ALERT_LEVELS = {0: "no alerts", 1: "text only", 2: "email only", 3: "text and email"}


def alert_channels(level: int) -> tuple[bool, bool]:
    """(text, email) for an alert level: 0 none, 1 text, 2 email, 3 both."""
    return bool(level & 1), bool(level & 2)


def parse_phone_numbers(raw: str | None) -> list[str]:
    """Parse a comma or semicolon separated list of E.164 numbers."""
    if not raw:
        return []
    numbers = []
    for part in re.split(r"[,;]", raw):
        if not part:
            continue
        part = part.strip()
        cleaned = re.sub(r"[\s()\-.]", "", part)
        if not E164.match(cleaned):
            raise ConfigError(
                f"Phone number {part!r} is not in E.164 form, e.g. +16125551234"
            )
        if cleaned not in numbers:
            numbers.append(cleaned)
    return numbers


def parse_emails(raw: str | None) -> list[str]:
    """Parse a comma or semicolon separated list of email addresses."""
    found = []
    for part in re.split(r"[,;]", raw or ""):
        part = part.strip()
        if not part:
            continue
        if not EMAIL.match(part):
            raise ConfigError(f"Email address {part!r} doesn't look right, e.g. you@example.com")
        if part.lower() not in (f.lower() for f in found):
            found.append(part)
    return found


@dataclass
class Config:
    # Twilio
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_from_number: str = ""
    alert_numbers: list[str] = field(default_factory=list)
    call_numbers: list[str] = field(default_factory=list)
    dry_run: bool = False  # log texts and calls instead of sending them

    # Public URL through the Cloudflare Tunnel (needed for MMS pictures and call acks)
    public_base_url: str = ""
    media_signing_secret: str = ""
    media_link_hours: int = 72

    # Email backup: every text is also emailed (blank SMTP_HOST or ALERT_EMAILS = off)
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_security: str = "starttls"  # starttls | ssl | none
    smtp_user: str = ""
    smtp_password: str = ""
    email_from: str = ""  # default: smtp_user
    alert_emails: list[str] = field(default_factory=list)
    email_max_attach_mb: float = 10.0

    # Temperature
    temp_sensor: str = "sht31"  # sht31 | bme280 | sim
    temp_i2c_address: int | None = None
    temp_poll_sec: float = 2.0
    high_temp_f: float = 150.0
    high_temp_reset_f: float = 10.0  # re-arm once it drops this far below high_temp_f
    rise_rate_f_per_min: float = 15.0
    rise_window_sec: float = 60.0
    low_temp_f: float | None = None  # blank = no freeze alert
    sensor_fail_count: int = 15  # consecutive failed reads before texting
    temp_sensor_remind_hours: float = 0.0  # 0 = text once when the sensor fails, no reminders

    # Part health texts
    health_text_gap_min: float = 15.0  # at most one fail/fix text per part this often

    # Motion and camera
    camera: str = "picamera2"  # picamera2 | sim
    motion_source: str = "both"  # camera | pir | either | both
    pir_gpio: int = 17
    motion_pixel_threshold: int = 25
    motion_area_pct: float = 1.0
    motion_text_cooldown_min: float = 10.0
    # Alert levels: 0 = no alerts, 1 = text only, 2 = email only, 3 = text and email
    motion_alert_level: int = 1
    temp_alert_level: int = 3
    clip_pre_sec: float = 5.0
    clip_post_sec: float = 30.0
    clip_max_sec: float = 300.0
    first_clip_sec: float = 10.0  # a motion alert's short first clip is sent after this; 0 = off
    video_width: int = 1280
    video_height: int = 720
    video_fps: int = 15
    camera_hflip: bool = False
    camera_vflip: bool = False
    timestamp_overlay: bool = True  # date and time burned into live view, clips and pictures
    timestamp_position: str = "top-left"  # top-left, top-right, bottom-left, bottom-right
    timestamp_scale: float = 1.0  # text size; 1.0 = 1/24 of the picture height

    # Alarm escalation
    siren_enabled: bool = True
    siren_gpio: int = 27
    siren_active_high: bool = True
    siren_max_sec: float = 300.0
    siren_feedback_gpio: int | None = None  # blank = no feedback wire from the siren
    siren_feedback_active_high: bool = True  # true for a resistor divider, false for an optocoupler
    siren_feedback_sec: float = 1.0  # how long a mismatch must last before it counts
    siren_supply_gpio: int | None = None  # blank = no wire from the 12 V adapter (before the relay)
    calls_enabled: bool = True
    call_repeat_min: float = 3.0
    call_max_rounds: int = 20

    # Schedules
    timezone: str = "America/Chicago"
    daily_check_time: str = "12:00"
    healthcheck_url: str = ""
    healthcheck_interval_sec: float = 300.0

    # Network watchdog (garagecam-netwatch service): WiFi backup when the wired link fails
    netwatch_enabled: bool = True
    network_state_file: Path = Path("/run/garagecam-net/state.json")

    # Storage
    data_dir: Path = Path("~/garagecam-data").expanduser()
    retention_days: int = 30
    min_free_gb: float = 5.0

    # Off-site backup to Cloudflare R2 (blank R2_ACCOUNT_ID = off)
    r2_account_id: str = ""
    r2_bucket: str = "garagecam"
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    backup_alert_min: float = 30.0  # files waiting this long with uploads failing = "not working"

    # Web
    web_host: str = "127.0.0.1"
    web_port: int = 8080

    simulate: bool = False
    # Settings that were blank in .env, with the default used instead (for the warning email)
    blank_defaults: dict[str, str] = field(default_factory=dict)

    @property
    def backup_enabled(self) -> bool:
        return bool(self.r2_account_id and self.r2_access_key_id and self.r2_secret_access_key)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Config":
        e = dict(os.environ if env is None else env)
        read: list[str] = []

        def g(name: str, default=None):
            read.append(name)
            return e.get(name, default)

        def choice(name: str, default: str) -> str:
            """A text setting; blank or missing = default."""
            return (g(name) or "").strip() or default

        simulate = _bool(g("SIMULATE"), False)
        alert = parse_phone_numbers(g("ALERT_PHONE_NUMBERS"))
        calls = parse_phone_numbers(g("CALL_PHONE_NUMBERS")) or list(alert)
        cfg = cls(
            twilio_account_sid=g("TWILIO_ACCOUNT_SID", "").strip(),
            twilio_auth_token=g("TWILIO_AUTH_TOKEN", "").strip(),
            twilio_from_number=g("TWILIO_FROM_NUMBER", "").strip(),
            alert_numbers=alert,
            call_numbers=calls,
            dry_run=_bool(g("DRY_RUN"), simulate),
            public_base_url=g("PUBLIC_BASE_URL", "").strip().rstrip("/"),
            media_signing_secret=g("MEDIA_SIGNING_SECRET", "").strip(),
            media_link_hours=_int(g("MEDIA_LINK_HOURS"), 72),
            smtp_host=g("SMTP_HOST", "").strip(),
            smtp_port=_int(g("SMTP_PORT"), 587),
            smtp_security=g("SMTP_SECURITY", "").strip().lower()
            or ("ssl" if _int(g("SMTP_PORT"), 587) == 465 else "starttls"),
            smtp_user=g("SMTP_USER", "").strip(),
            smtp_password=g("SMTP_PASSWORD", "").strip(),
            email_from=g("EMAIL_FROM", "").strip(),
            alert_emails=parse_emails(g("ALERT_EMAILS")),
            email_max_attach_mb=_float(g("EMAIL_MAX_ATTACH_MB"), 10.0),
            temp_sensor=choice("TEMP_SENSOR", "sim" if simulate else "sht31").lower(),
            temp_i2c_address=_int(g("TEMP_I2C_ADDRESS"), None),
            temp_poll_sec=_float(g("TEMP_POLL_SEC"), 2.0),
            high_temp_f=_float(g("HIGH_TEMP_F"), 150.0),
            high_temp_reset_f=_float(g("HIGH_TEMP_RESET_F"), 10.0),
            rise_rate_f_per_min=_float(g("RISE_RATE_F_PER_MIN"), 15.0),
            rise_window_sec=_float(g("RISE_WINDOW_SEC"), 60.0),
            low_temp_f=_float(g("LOW_TEMP_F"), None),
            sensor_fail_count=_int(g("SENSOR_FAIL_COUNT"), 15),
            temp_sensor_remind_hours=_float(g("TEMP_SENSOR_REMIND_HOURS"), 0.0),
            health_text_gap_min=_float(g("HEALTH_TEXT_GAP_MIN"), 15.0),
            camera=choice("CAMERA", "sim" if simulate else "picamera2").lower(),
            motion_source=choice("MOTION_SOURCE", "both").lower(),
            pir_gpio=_int(g("PIR_GPIO"), 17),
            motion_pixel_threshold=_int(g("MOTION_PIXEL_THRESHOLD"), 25),
            motion_area_pct=_float(g("MOTION_AREA_PCT"), 1.0),
            motion_text_cooldown_min=_float(g("MOTION_TEXT_COOLDOWN_MIN"), 10.0),
            motion_alert_level=_int(g("MOTION_ALERT_LEVEL"), 1),
            temp_alert_level=_int(g("TEMP_ALERT_LEVEL"), 3),
            clip_pre_sec=_float(g("CLIP_PRE_SEC"), 5.0),
            clip_post_sec=_float(g("CLIP_POST_SEC"), 30.0),
            clip_max_sec=_float(g("CLIP_MAX_SEC"), 300.0),
            first_clip_sec=_float(g("FIRST_CLIP_SEC"), 10.0),
            video_width=_int(g("VIDEO_WIDTH"), 1280),
            video_height=_int(g("VIDEO_HEIGHT"), 720),
            video_fps=_int(g("VIDEO_FPS"), 15),
            camera_hflip=_bool(g("CAMERA_HFLIP"), False),
            camera_vflip=_bool(g("CAMERA_VFLIP"), False),
            timestamp_overlay=_bool(g("TIMESTAMP_OVERLAY"), True),
            timestamp_position=choice("TIMESTAMP_POSITION", "top-left").lower(),
            timestamp_scale=_float(g("TIMESTAMP_SCALE"), 1.0),
            siren_enabled=_bool(g("SIREN_ENABLED"), True),
            siren_gpio=_int(g("SIREN_GPIO"), 27),
            siren_active_high=_bool(g("SIREN_ACTIVE_HIGH"), True),
            siren_max_sec=_float(g("SIREN_MAX_SEC"), 300.0),
            siren_feedback_gpio=_int(g("SIREN_FEEDBACK_GPIO"), None),
            siren_feedback_active_high=_bool(g("SIREN_FEEDBACK_ACTIVE_HIGH"), True),
            siren_feedback_sec=_float(g("SIREN_FEEDBACK_SEC"), 1.0),
            siren_supply_gpio=_int(g("SIREN_SUPPLY_GPIO"), None),
            calls_enabled=_bool(g("CALLS_ENABLED"), True),
            call_repeat_min=_float(g("CALL_REPEAT_MIN"), 3.0),
            call_max_rounds=_int(g("CALL_MAX_ROUNDS"), 20),
            timezone=choice("TIMEZONE", "America/Chicago"),
            daily_check_time=choice("DAILY_CHECK_TIME", "12:00"),
            healthcheck_url=g("HEALTHCHECK_URL", "").strip(),
            healthcheck_interval_sec=_float(g("HEALTHCHECK_INTERVAL_SEC"), 300.0),
            netwatch_enabled=_bool(g("NETWATCH_ENABLED"), True),
            network_state_file=Path(g("NETWORK_STATE_FILE", "").strip() or "/run/garagecam-net/state.json"),
            data_dir=Path(g("DATA_DIR", "") or ("./data" if simulate else "~/garagecam-data")).expanduser(),
            retention_days=_int(g("RETENTION_DAYS"), 30),
            min_free_gb=_float(g("MIN_FREE_GB"), 5.0),
            r2_account_id=g("R2_ACCOUNT_ID", "").strip(),
            r2_bucket=choice("R2_BUCKET", "garagecam"),
            r2_access_key_id=g("R2_ACCESS_KEY_ID", "").strip(),
            r2_secret_access_key=g("R2_SECRET_ACCESS_KEY", "").strip(),
            backup_alert_min=_float(g("BACKUP_ALERT_MIN"), 30.0),
            web_host=choice("WEB_HOST", "127.0.0.1"),
            web_port=_int(g("WEB_PORT"), 8080),
            simulate=simulate,
        )
        for name in read:
            if name in e and not (e[name] or "").strip():
                cfg.blank_defaults[name] = _blank_default(name, getattr(cfg, FIELD_FOR.get(name, name.lower())))
        cfg.blank_defaults.update(other_service_blank_defaults(e))
        cfg.validate()
        return cfg

    def validate(self) -> None:
        problems = []
        if not self.dry_run:
            for name in ("twilio_account_sid", "twilio_auth_token", "twilio_from_number"):
                if not getattr(self, name):
                    problems.append(f"{name.upper()} is required unless DRY_RUN=true")
            if not self.alert_numbers:
                problems.append("ALERT_PHONE_NUMBERS needs at least one number")
        if self.public_base_url and not self.media_signing_secret:
            problems.append("MEDIA_SIGNING_SECRET is required when PUBLIC_BASE_URL is set")
        for name in ("motion_alert_level", "temp_alert_level"):
            if getattr(self, name) not in ALERT_LEVELS:
                problems.append(f"{name.upper()} must be 0 (none), 1 (text), 2 (email) or 3 (both)")
        if self.smtp_host and self.alert_emails:
            if self.smtp_security not in {"starttls", "ssl", "none"}:
                problems.append("SMTP_SECURITY must be starttls, ssl or none")
            if not (self.email_from or self.smtp_user):
                problems.append("EMAIL_FROM (or SMTP_USER) is required when SMTP_HOST is set")
            elif not EMAIL.match(self.email_from or self.smtp_user):
                problems.append("EMAIL_FROM must be an email address (SMTP_USER is used when it is blank)")
            if self.smtp_user and not self.smtp_password:
                problems.append("SMTP_PASSWORD is required when SMTP_USER is set")
            if not 1 <= self.smtp_port <= 65535:
                problems.append("SMTP_PORT must be 1 to 65535")
        r2 = {"R2_ACCOUNT_ID": self.r2_account_id, "R2_ACCESS_KEY_ID": self.r2_access_key_id,
              "R2_SECRET_ACCESS_KEY": self.r2_secret_access_key}
        if any(r2.values()) and not all(r2.values()):
            missing = ", ".join(k for k, v in r2.items() if not v)
            problems.append(f"Off-site backup needs all of R2_ACCOUNT_ID, R2_ACCESS_KEY_ID and "
                            f"R2_SECRET_ACCESS_KEY (missing {missing}); leave all three blank to turn it off")
        if self.r2_account_id and not re.fullmatch(r"[0-9a-f]{32}", self.r2_account_id):
            problems.append("R2_ACCOUNT_ID must be the 32-character Cloudflare account ID")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", self.r2_bucket):
            problems.append("R2_BUCKET must be 3-63 lower-case letters, digits or dashes, e.g. garagecam")
        if self.motion_source not in {"camera", "pir", "either", "both"}:
            problems.append("MOTION_SOURCE must be camera, pir, either or both")
        if self.temp_sensor not in {"bme280", "sht31", "sim"}:
            problems.append("TEMP_SENSOR must be bme280, sht31 or sim")
        if self.camera not in {"picamera2", "sim"}:
            problems.append("CAMERA must be picamera2 or sim")
        if self.timestamp_position not in {"top-left", "top-right", "bottom-left", "bottom-right"}:
            problems.append("TIMESTAMP_POSITION must be top-left, top-right, bottom-left or bottom-right")
        if not (0.5 <= self.timestamp_scale <= 2):
            problems.append("TIMESTAMP_SCALE must be between 0.5 and 2 (1 = normal size)")
        m = re.match(r"^(\d{1,2}):(\d{2})$", self.daily_check_time)
        if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
            problems.append("DAILY_CHECK_TIME must be a time of day like 12:00 (00:00 to 23:59)")
        try:
            ZoneInfo(self.timezone)
        except Exception:
            problems.append(f"TIMEZONE {self.timezone!r} is not a known time zone, e.g. America/Chicago")
        # Settings that control polling, timeouts and retries: a zero, negative, nan
        # or inf value would spin a loop, never fire, or never stop.
        for name in ("temp_poll_sec", "rise_window_sec", "rise_rate_f_per_min", "siren_max_sec",
                     "call_repeat_min", "healthcheck_interval_sec", "clip_post_sec", "clip_max_sec",
                     "media_link_hours", "siren_feedback_sec", "backup_alert_min"):
            value = getattr(self, name)
            if not (isinstance(value, (int, float)) and math.isfinite(value) and value > 0):
                problems.append(f"{name.upper()} must be a number above 0 (got {value})")
        for name in ("sensor_fail_count", "call_max_rounds", "retention_days"):
            if getattr(self, name) < 1:
                problems.append(f"{name.upper()} must be 1 or more")
        for name in ("high_temp_f", "high_temp_reset_f", "health_text_gap_min", "motion_text_cooldown_min",
                     "temp_sensor_remind_hours", "min_free_gb", "clip_pre_sec", "motion_area_pct", "first_clip_sec",
                     "email_max_attach_mb"):
            value = getattr(self, name)
            if not math.isfinite(value) or value < 0:
                problems.append(f"{name.upper()} must be a number 0 or above (got {value})")
        if self.siren_enabled:
            used = {self.siren_gpio: "SIREN_GPIO"}
            if self.motion_source != "camera":
                used[self.pir_gpio] = "PIR_GPIO"
            for name in ("siren_feedback_gpio", "siren_supply_gpio"):
                pin = getattr(self, name)
                if pin is None:
                    continue
                if pin in used:
                    problems.append(f"{name.upper()} can't be the same pin as {used[pin]}")
                elif pin in (2, 3):
                    problems.append(f"{name.upper()} can't be GPIO2 or GPIO3: the temperature sensor uses them")
                elif not 0 <= pin <= 27:
                    problems.append(f"{name.upper()} must be a GPIO number from 0 to 27, e.g. 22")
                used[pin] = name.upper()
        if self.first_clip_sec >= self.clip_max_sec:
            problems.append("FIRST_CLIP_SEC must be less than CLIP_MAX_SEC (or 0 to turn it off)")
        if problems:
            raise ConfigError("; ".join(problems))
