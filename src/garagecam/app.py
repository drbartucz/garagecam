"""Wires the parts together and runs the background loops."""

from __future__ import annotations

import logging
import queue
import tempfile
import threading
import time
import urllib.request
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import netwatch, sysinfo
from .alarm import AlarmManager
from .backup import Backup, make_client
from .clipjoin import join_clips
from .camera import Camera, MotionDetector, NoCamera, make_camera
from .config import Config, alert_channels
from .gpio import PIR, POWER_POLL_SEC, Siren, SirenPower, SupplyPower
from .health import Health, explain
from .notify import Notifier
from .storage import Storage
from .temperature import TempMonitor, make_sensor

log = logging.getLogger(__name__)

RETRY_SEC = 60  # how often to try reopening a part that isn't working
CAMERA_RETRY_SEC = 300
CAMERA_FAIL_COUNT = 10  # motion loop errors in a row before the camera counts as failed
SNAPSHOT_TIMEOUT_SEC = 10  # a text waits at most this long for its picture
DAILY_RETRIES = 3  # extra tries for numbers Twilio didn't accept, DAILY_RETRY_MIN apart
DAILY_RETRY_MIN = 10
HEALTH_RETRY_SEC = 60  # a part health text that couldn't be sent is tried again this often
NETWATCH_GRACE_SEC = 180  # after start, how long the watchdog's state file may be missing
FALLBACK_DATA_DIR = Path(tempfile.gettempdir()) / "garagecam-data"


def daily_check_due(now_local: datetime, last_sent_date: str | None, hhmm: str) -> bool:
    """True once the daily time has passed today and today's check has not gone out.
    A Pi that was off at noon sends it when it comes back, the same day."""
    hour, minute = (int(x) for x in hhmm.split(":"))
    target = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return now_local >= target and last_sent_date != now_local.date().isoformat()


def open_storage(cfg: Config) -> tuple[Storage, str | None]:
    """Storage under DATA_DIR, or under a temporary folder if DATA_DIR can't be used,
    so the heat alarm keeps running. Returns (storage, reason DATA_DIR failed)."""
    try:
        return Storage(cfg.data_dir, cfg.retention_days, cfg.min_free_gb), None
    except OSError as err:
        fallback = FALLBACK_DATA_DIR
        reason = (f"can't use DATA_DIR {cfg.data_dir} ({explain(err)}); "
                  f"saving to {fallback} for now, which is lost on reboot")
        cfg.data_dir = fallback
        return Storage(fallback, cfg.retention_days, cfg.min_free_gb), reason


@dataclass
class MotionEvent:
    """A motion alert's clip: recorded as first (FIRST_CLIP_SEC) + rest, then joined into full."""
    full: Path
    started: float
    when: str
    first: Path | None = None
    rest: Path | None = None
    ended: float = 0.0
    hit_max: bool = False


def _duration(sec: float) -> str:
    sec = max(1, round(sec))
    if sec < 60:
        return f"{sec} s"
    m, s = divmod(sec, 60)
    return f"{m} min {s} s" if s else f"{m} min"


class GarageCam:
    """Every hardware part is optional at run time: one that can't start is marked
    not working in self.health, retried every minute, and the rest keep running."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.tz = ZoneInfo(cfg.timezone)
        self.health = Health(cfg.health_text_gap_min * 60)
        h = self.health
        h.add("temp", f"Temperature sensor ({cfg.temp_sensor.upper()})",
              remind_sec=cfg.temp_sensor_remind_hours * 3600 or None)
        h.add("camera", "Camera")
        if cfg.motion_source != "camera":
            h.add("pir", "Motion sensor (PIR)")
        if cfg.siren_enabled:
            h.add("siren", "Siren relay")
            if cfg.siren_feedback_gpio is not None:
                h.add("siren_power", "Siren power (feedback wire)")
            if cfg.siren_supply_gpio is not None:
                h.add("siren_supply", "Siren 12 V adapter")
        h.add("storage", "Storage")
        self.watch_network = cfg.netwatch_enabled and not cfg.simulate
        if self.watch_network:
            h.add("network", "Wired network (UniFi bridge)")
        self.network: dict | None = None  # last state read from the network watchdog
        h.add("texts", "Twilio texts")
        if cfg.smtp_host and cfg.alert_emails:
            h.add("email", "Email")
        if cfg.backup_enabled:
            h.add("backup", "Off-site backup (Cloudflare R2)")

        self.storage, storage_problem = open_storage(cfg)
        if storage_problem:
            h.fail("storage", storage_problem)
        self.storage.on_write = self._storage_wrote
        self._recording: set[Path] = set()  # clip files being written right now
        self.backup: Backup | None = None
        if cfg.backup_enabled:
            self.backup = Backup(cfg.data_dir, make_client(cfg), busy=lambda: set(self._recording))
            self.backup.on_result = self._backup_result
        self.notifier = Notifier(cfg, cfg.data_dir)
        self.notifier.on_result = self._texts_result
        self.notifier.mailer.on_result = self._email_result
        self.siren = Siren(cfg.siren_enabled, cfg.siren_gpio, cfg.siren_active_high, cfg.siren_max_sec, cfg.simulate)
        self.siren.on_result = self._siren_result
        self._open_siren()
        self.siren_power: SirenPower | None = None
        if cfg.siren_enabled and cfg.siren_feedback_gpio is not None:
            self.siren_power = SirenPower(self.siren, cfg.siren_feedback_gpio, cfg.siren_feedback_active_high,
                                          cfg.siren_feedback_sec, cfg.simulate)
            self._open_siren_power()
        self.siren_supply: SupplyPower | None = None
        if cfg.siren_enabled and cfg.siren_supply_gpio is not None:
            self.siren_supply = SupplyPower(cfg.siren_supply_gpio, cfg.siren_feedback_active_high,
                                            cfg.siren_feedback_sec, cfg.simulate)
            self._open_siren_supply()
        self.alarm = AlarmManager(cfg, self.notifier, self.siren, self.storage.log_event)
        self.sensor = None
        self._open_sensor()
        self.temps = TempMonitor(cfg.high_temp_f, cfg.high_temp_reset_f, cfg.rise_rate_f_per_min,
                                 cfg.rise_window_sec, cfg.low_temp_f, cfg.sensor_fail_count)
        self.camera: Camera = NoCamera("not started")
        self._camera_errors = 0
        self._open_camera(start=False)
        self.pir = PIR(cfg.pir_gpio, cfg.simulate) if cfg.motion_source != "camera" else None
        self._open_pir()
        self.motion = MotionDetector(cfg.motion_pixel_threshold, cfg.motion_area_pct)

        self.minute_temps: deque[tuple[float, float]] = deque(maxlen=24 * 60)
        # The 24 h range survives a restart: start from what was logged.
        self.minute_temps.extend(self.storage.temps_since(time.time() - 86400))
        self.motion_active = False
        self.last_motion_text = 0.0
        self._event: MotionEvent | None = None  # the motion alert being recorded
        self._msgs: queue.Queue = queue.Queue()
        self._msg_worker: threading.Thread | None = None
        self.started = time.time()
        self._stop = threading.Event()
        self._health_retry_at = 0.0
        self._daily: dict | None = None  # today's daily check progress (also in state.json)

    # ------------------------------------------------------------------ lifecycle

    @property
    def sensor_ok(self) -> bool:
        return self.health.is_ok("temp")

    # ------------------------------------------------------------------ parts

    def _open_sensor(self) -> None:
        try:
            self.sensor = make_sensor(self.cfg.temp_sensor, self.cfg.temp_i2c_address, self.cfg.data_dir)
            log.info("Temperature sensor opened")
        except Exception as err:
            self.sensor = None
            self.health.fail("temp", explain(err))
        # Marked working only after its first good reading, in _temp_loop.

    def _open_camera(self, start: bool) -> None:
        old, self.camera = self.camera, NoCamera("reopening")
        try:
            old.close()
        except Exception:
            pass
        try:
            cam = make_camera(self.cfg)
            if start:
                try:
                    cam.start()
                except Exception:
                    cam.close()
                    raise
            self.camera = cam
            self._camera_errors = 0
            self.health.ok("camera")
        except Exception as err:
            reason = explain(err, "camera")
            self.camera = NoCamera(reason)
            self.health.fail("camera", reason)

    def _open_pir(self) -> None:
        if self.pir is None:
            return
        try:
            self.pir.open()
            self.health.ok("pir")
        except Exception as err:
            self.health.fail("pir", explain(err))

    def _open_siren(self) -> None:
        if not self.cfg.siren_enabled:
            return
        try:
            self.siren.open()
            self.health.ok("siren")
        except Exception as err:
            self.health.fail("siren", explain(err))

    def _open_siren_power(self) -> None:
        try:
            self.siren_power.open()
        except Exception as err:
            self.health.fail("siren_power", f"feedback pin GPIO{self.cfg.siren_feedback_gpio} "
                                            f"couldn't be opened ({explain(err)})")
        # Marked working once the wire agrees with the siren, in _siren_power_loop.

    def _open_siren_supply(self) -> None:
        try:
            self.siren_supply.open()
        except Exception as err:
            self.health.fail("siren_supply", f"pin GPIO{self.cfg.siren_supply_gpio} "
                                             f"couldn't be opened ({explain(err)})")

    def _siren_power_loop(self) -> None:
        """Read the siren and 12 V adapter feedback wires; report what they show."""
        watched = [(part, mon) for part, mon in (("siren_power", self.siren_power),
                                                  ("siren_supply", self.siren_supply)) if mon is not None]
        while not self._stop.is_set():
            for part, mon in watched:
                try:
                    result = mon.check(time.monotonic())
                    if result is None:
                        continue
                    ok, reason = result
                    if ok:
                        self.health.ok(part)
                    else:
                        self.health.fail(part, reason)
                        self.storage.log_event(part, problem=reason)
                except Exception:
                    log.exception("Reading the %s feedback wire failed", part)
            self._stop.wait(POWER_POLL_SEC)

    def _storage_wrote(self, err) -> None:
        if err is None:
            if self.cfg.data_dir == FALLBACK_DATA_DIR:
                return  # still on the fallback folder: stays failed until restart
            self.health.ok("storage")
        else:
            self.health.fail("storage", f"can't write to {self.cfg.data_dir} ({explain(err)})")

    def _siren_result(self, ok: bool, err, command: str = "on") -> None:
        if ok:
            self.health.ok("siren")
        elif command == "off":
            self.health.fail("siren", f"relay refused OFF, so the siren may still be sounding; "
                                      f"retrying every few seconds ({explain(err)})")
        else:
            self.health.fail("siren", f"relay refused ON ({explain(err)})")

    def _texts_result(self, sent: int, tried: int, err) -> None:
        if tried and sent == 0:
            text = str(err)
            if "name resolution" in text.lower() or "failed to resolve" in text.lower():
                reason = "can't reach Twilio: no internet connection"
            else:
                reason = f"Twilio refused or unreachable ({text[:200]})"
            self.health.fail("texts", reason)
        elif sent:
            self.health.ok("texts")

    def _email_result(self, ok: bool, err) -> None:
        if ok:
            self.health.ok("email")
        else:
            self.health.fail("email", f"mail server refused or unreachable ({explain(err)})")

    def _backup_result(self, ok: bool, reason: str) -> None:
        """Uploads are retried quietly; the part counts as not working only once files
        have waited BACKUP_ALERT_MIN with uploads failing the whole time."""
        b = self.backup
        if ok:
            self.health.ok("backup")
        elif b and b.failing_since is not None and time.time() - b.failing_since >= self.cfg.backup_alert_min * 60:
            self.health.fail("backup", f"{b.waiting} file(s) not copied off the Pi ({reason})")

    def _backed_up(self, path) -> None:
        """A clip or picture is finished: copy it off the Pi now."""
        if self.backup is not None and path is not None:
            self.backup.done(path)

    def _retry_failed(self, now: float) -> None:
        """Try again to open parts that aren't working."""
        if self.sensor is None:
            self._open_sensor()
        if self.pir is not None and not self.pir.working:
            self._open_pir()
        if self.cfg.siren_enabled and not self.siren.working:
            self._open_siren()
        if self.siren_power is not None and not self.siren_power.working:
            self._open_siren_power()
        if self.siren_supply is not None and not self.siren_supply.working:
            self._open_siren_supply()
        if not self.health.is_ok("camera") and now >= self._next_camera_retry:
            self._next_camera_retry = now + CAMERA_RETRY_SEC
            log.info("Trying to reopen the camera")
            self._open_camera(start=True)

    def _check_network(self, now: float) -> None:
        """Read the network watchdog's state: on the WiFi backup counts as the wired
        network not working, so you get one text when it switches and one when it's back."""
        st = netwatch.read_state(self.cfg.network_state_file)
        self.network = st
        if st is None:
            if now - self.started >= NETWATCH_GRACE_SEC:
                self.health.fail("network", "can't tell: the network watchdog (garagecam-netwatch) isn't running")
            return
        try:
            age = now - float(st.get("updated", 0))
            stale_after = max(NETWATCH_GRACE_SEC, 3 * float(st.get("interval_sec", 30)))
        except (TypeError, ValueError):
            age, stale_after = float("inf"), 0
        if age > stale_after:
            self.health.fail("network", "can't tell: the network watchdog (garagecam-netwatch) stopped updating")
        elif st.get("mode") == "wifi":
            # Always the same reason: the watchdog's file can lag WiFi joining by up
            # to 30 s, and any text that gets out at all came over the WiFi backup.
            self.health.fail("network", "Ethernet can't reach the router or internet; using the WiFi backup")
        else:
            self.health.ok("network")

    def network_text(self) -> str | None:
        """'Network: wired.' or 'Network: WiFi backup (signal 70%).' for the daily check."""
        st = self.network
        if not self.watch_network or not st:
            return None
        if st.get("mode") == "wifi":
            if not st.get("wifi_connection"):
                return "Network: wired down, WiFi backup not connected."
            sig = st.get("wifi_signal")
            return "Network: WiFi backup" + (f" (signal {sig}%)." if isinstance(sig, int) else ".")
        return "Network: wired."

    def _fmt_time(self, ts: float) -> str:
        t = datetime.fromtimestamp(ts, self.tz)
        when = f"{t:%I:%M %p}".lstrip("0")
        return when if t.date() == datetime.now(self.tz).date() else f"{t:%b} {t.day} {when}"

    def flush_health(self) -> None:
        """Text (and email) any part that stopped or started working since the last
        text. If neither the text nor the email got out, for example because the
        network was down or the Pi was still moving to the WiFi backup, the changes
        are put back and tried again HEALTH_RETRY_SEC later, with the reasons as
        they are then."""
        now = time.time()
        if now < self._health_retry_at:
            return
        found = self.health.pending(self._fmt_time)
        if not found:
            return
        body, marked = found
        texted = self.notifier.text(body, email=False)
        emailed = self.notifier.email(body)
        if texted or emailed:
            self._health_retry_at = 0.0
            self.storage.log_event("health", message=body)
            if texted:
                self.health.settle("texts")  # this text got through: no "working again" for Twilio
        else:
            self._health_retry_at = now + HEALTH_RETRY_SEC
            self.health.unsend(marked)
            log.warning("Part health text not sent; trying again in %d s", HEALTH_RETRY_SEC)

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        self._next_camera_retry = time.time() + CAMERA_RETRY_SEC
        if self.health.is_ok("camera"):
            try:
                self.camera.start()
            except Exception as err:
                self.camera.close()
                reason = explain(err, "camera")
                self.camera = NoCamera(reason)
                self.health.fail("camera", reason)
        for target, name in ((self._temp_loop, "temperature"), (self._motion_loop, "motion"),
                             (self._schedule_loop, "schedule"), (self._heartbeat_loop, "heartbeat")):
            threading.Thread(target=target, name=name, daemon=True).start()
        if self.siren_power is not None or self.siren_supply is not None:
            threading.Thread(target=self._siren_power_loop, name="siren-power", daemon=True).start()
        self.storage.log_event("started", problems=[p.label for p in self.health.problems()])
        threading.Thread(target=self._warn_blank_defaults, name="blank-defaults", daemon=True).start()
        if self.backup is not None:
            self.backup.start()
        if self.health.all_ok:
            log.info("garagecam running, all parts working")
        else:
            log.warning("garagecam running WITHOUT: %s",
                        "; ".join(f"{p.label} ({p.reason})" for p in self.health.problems()))

    BLANK_DEFAULTS_FILE = "blank_defaults_warned.txt"

    def _warn_blank_defaults(self) -> None:
        """Email a warning listing the settings left blank in .env and the default each one
        uses (Config.blank_defaults). Sent once, and again only when the list changes, so
        restarts (auto-deploy) don't repeat it. Not sent if email is off or fails (retried
        at the next start)."""
        try:
            blank = self.cfg.blank_defaults
            marker = self.cfg.data_dir / self.BLANK_DEFAULTS_FILE
            listed = "\n".join(f"{k} = {v}" for k, v in sorted(blank.items()))
            if blank:
                log.warning("Blank in .env, using defaults: %s", listed.replace("\n", "; "))
            try:
                warned = marker.read_text(encoding="utf-8").strip()
            except OSError:
                warned = ""
            if warned == listed:
                return
            if blank:
                body = (f"Garage cam settings warning. These {len(blank)} settings are blank in .env, so "
                        f"their defaults are being used:\n\n{listed}\n\nTo change one, set it in "
                        f"~/garagecam/.env (vi ~/garagecam/.env), then: sudo systemctl restart garagecam. "
                        f"You'll get this email again only if the list changes.")
                if not self.notifier.email(body):
                    return  # not sent (email off or failed): try again next start
            marker.write_text(listed + "\n" if listed else "", encoding="utf-8")
        except Exception:
            log.exception("Blank-settings warning failed")

    def stop(self) -> None:
        self._stop.set()
        if self.backup is not None:
            self.backup.stop()
        self.siren.off()
        self.camera.stop()
        self.siren.close()
        for mon in (self.siren_power, self.siren_supply):
            if mon is not None:
                mon.close()
        if self.pir:
            self.pir.close()

    def snapshot(self, kind: str):
        """A picture, or None if the camera isn't working, fails, or takes longer
        than SNAPSHOT_TIMEOUT_SEC (then the text goes out without one)."""
        if not self.health.is_ok("camera"):
            return None
        box: list = []

        def take():
            try:
                box.append(self.camera.snapshot(self.storage.snapshot_path(kind)))
            except Exception as err:
                log.warning("Snapshot failed: %s", err)

        t = threading.Thread(target=take, name="snapshot", daemon=True)
        t.start()
        t.join(SNAPSHOT_TIMEOUT_SEC)
        if t.is_alive():
            self.health.fail("camera", f"a picture took longer than {SNAPSHOT_TIMEOUT_SEC} s (camera stuck)")
            return None
        picture = box[0] if box else None
        self._backed_up(picture)
        return picture

    # ------------------------------------------------------------------ temperature

    def _temp_loop(self) -> None:
        last_logged_minute = None
        while not self._stop.is_set():
            sensor = self.sensor
            if sensor is None:  # couldn't be opened; the schedule loop retries it
                self._stop.wait(self.cfg.temp_poll_sec)
                continue
            try:
                reading = sensor.read()
                events = self.temps.add(reading)
                self.health.ok("temp")
                minute = int(reading.ts // 60)
                if minute != last_logged_minute:
                    last_logged_minute = minute
                    self.minute_temps.append((reading.ts, reading.temp_f))
                    self.storage.log_temp(reading.temp_f, reading.humidity)
            except Exception as err:  # sensor unplugged, I2C glitch, ...
                log.warning("Temperature read failed: %s", err)
                events = self.temps.read_failed(err)
                if events:  # failed sensor_fail_count times in a row
                    self.health.fail("temp", explain(err))
                    self.sensor = None  # reopen it from scratch on the next retry
            for ev in events:
                self._handle_temp_event(ev)
            self._stop.wait(self.cfg.temp_poll_sec)

    def _handle_temp_event(self, ev) -> None:
        if ev.kind in ("sensor_fail", "sensor_ok"):
            return  # reported through self.health
        log.warning("Temperature event %s: %s", ev.kind, ev.message)
        try:
            self.storage.log_event("temperature", type=ev.kind, temp_f=ev.temp_f, rate=ev.rate_f_per_min)
        except Exception:
            log.exception("Couldn't log the temperature event")
        take_picture = lambda: self.snapshot(ev.kind)  # noqa: E731
        level = self.cfg.temp_alert_level
        if ev.escalate:
            # Siren first; the picture and texts follow in the background. The
            # alert level picks text and/or email; calls and siren have their own
            # switches (CALLS_ENABLED, SIREN_ENABLED).
            self.alarm.trigger(ev.kind, ev.message, take_picture, level=level)
        elif level:
            threading.Thread(target=lambda: self.notifier.alert(ev.message, take_picture(), level),
                             name="temp-text", daemon=True).start()
        else:
            log.info("Temperature alert not sent (TEMP_ALERT_LEVEL=0)")

    # ------------------------------------------------------------------ motion

    def motion_source(self) -> str:
        """MOTION_SOURCE, except that with one of camera and PIR down, the other
        is used alone so motion is still caught."""
        src = self.cfg.motion_source
        cam_ok = self.health.is_ok("camera")
        pir_ok = self.pir is not None and self.health.is_ok("pir")
        if src in ("both", "either"):
            if cam_ok and not pir_ok:
                return "camera"
            if pir_ok and not cam_ok:
                return "pir"
            if not cam_ok and not pir_ok:
                return "none"
        if src == "camera" and not cam_ok or src == "pir" and not pir_ok:
            return "none"
        return src

    def _motion_now(self) -> bool:
        src = self.motion_source()
        if src == "none":
            return False
        cam = False
        if src != "pir":
            try:
                cam = self.motion.update(self.camera.motion_frame())
                self._camera_errors = 0
            except Exception as err:
                self._camera_errors += 1
                if self._camera_errors >= CAMERA_FAIL_COUNT:
                    self.health.fail("camera", explain(err, "camera"))
                raise
        pir = self.pir.active() if self.pir and src != "camera" else False
        return {"camera": cam, "pir": pir, "either": cam or pir, "both": cam and pir}[src]

    def _motion_loop(self) -> None:
        clip_started = last_seen = 0.0
        warmup_until = time.time() + 10  # let exposure settle after start
        while not self._stop.is_set():
            try:
                now = time.time()
                moving = self._motion_now() and now > warmup_until
                if moving:
                    last_seen = now
                    if not self.motion_active:
                        self.motion_active = True
                        clip_started = now
                        self._start_clip(now)
                elif self.motion_active and now - last_seen > self.cfg.clip_post_sec:
                    self._end_clip()
                if self.motion_active and now - clip_started > self.cfg.clip_max_sec:
                    self._end_clip(hit_max=True)  # a new clip starts if motion is still going
                self._maybe_split(now)
            except Exception as err:
                if self._camera_errors <= 1:
                    log.exception("Motion loop error")
                else:
                    log.warning("Motion loop error: %s", err)
                self._stop.wait(5)
            self._stop.wait(0.2)

    # Motion alerts come in three stages (John's plan, 2026-12-13), each sent as
    # MOTION_ALERT_LEVEL says (1 text, 2 email, 3 both; 0 none): 1) right away, with a picture and the live link; 2) once the first
    # FIRST_CLIP_SEC of video are recorded, a link to that short clip; 3) when the
    # motion has stopped for CLIP_POST_SEC (or after CLIP_MAX_SEC), a link to the
    # full clip. Clips outside an alert (the cooldown) are saved without messages.

    def _start_clip(self, now: float) -> None:
        clip = self.storage.clip_path()
        # MOTION_ALERT_LEVEL=0: clips are still saved, but no alerts go out.
        alert = (self.cfg.motion_alert_level > 0
                 and now - self.last_motion_text >= self.cfg.motion_text_cooldown_min * 60)
        ev = None
        record = clip
        if alert:
            ev = MotionEvent(full=clip, started=now, when=self._fmt_time(now))
            if self.cfg.first_clip_sec > 0:
                record = ev.first = clip.with_name(clip.stem + "_first" + clip.suffix)
            self.last_motion_text = now
        self._event = ev
        self._recording = {record}
        self.camera.start_clip(record)
        self.storage.log_event("motion", clip=str(clip.relative_to(self.cfg.data_dir)), alert=alert)
        if alert:
            self._motion_alert(ev)

    def _maybe_split(self, now: float) -> None:
        ev = self._event
        if (ev and self.motion_active and ev.first and not ev.rest
                and now - ev.started >= self.cfg.first_clip_sec):
            ev.rest = ev.full.with_name(ev.full.stem + "_rest" + ev.full.suffix)
            self._recording = {ev.rest}
            self.camera.split_clip(ev.rest)
            self._backed_up(ev.first)  # the first seconds go off the Pi while the rest records
            self._queue_message(self._first_clip_message, ev)

    def _end_clip(self, hit_max: bool = False) -> None:
        self.camera.stop_clip()
        self.motion_active = False
        recorded, self._recording = self._recording, set()
        ev, self._event = self._event, None
        if not ev:
            for path in recorded:  # a clip outside an alert (cooldown or alerts off)
                self._backed_up(path)
        if ev:
            ev.ended, ev.hit_max = time.time(), hit_max
            self._queue_message(self._full_clip_message, ev)

    def _queue_message(self, fn, *args) -> None:
        """Motion messages go out one at a time, in order, off the motion loop."""
        if self._msg_worker is None or not self._msg_worker.is_alive():
            self._msg_worker = threading.Thread(target=self._message_worker, name="motion-messages", daemon=True)
            self._msg_worker.start()
        self._msgs.put((fn, args))

    def _message_worker(self) -> None:
        while True:
            fn, args = self._msgs.get()
            try:
                fn(*args)
            except Exception:
                log.exception("Motion message failed")
            finally:
                self._msgs.task_done()

    def _live(self) -> str:
        return f" Live: {self.cfg.public_base_url}" if self.cfg.public_base_url else ""

    def _motion_alert(self, ev: "MotionEvent") -> None:
        picture = self.snapshot("motion")
        body = f"Motion in the garage at {ev.when}.{self._live()}"
        level = self.cfg.motion_alert_level
        if self.cfg.siren_enabled and alert_channels(level)[0]:
            body += " Reply SIREN to sound the siren."
        self._queue_message(self.notifier.alert, body, picture, level)

    @staticmethod
    def _usable(path: Path | None) -> bool:
        try:
            return path is not None and path.stat().st_size > 0
        except OSError:
            return False

    def _first_clip_message(self, ev: "MotionEvent") -> None:
        link = self.notifier.link_for(ev.first) if self._usable(ev.first) else None
        if not link:
            log.info("No first clip to send for %s", ev.full.name)
            return
        secs = round(self.cfg.first_clip_sec)
        self.notifier.alert(f"Garage motion at {ev.when}: first {secs} seconds. Clip: {link}{self._live()}",
                            level=self.cfg.motion_alert_level)

    def _full_clip_message(self, ev: "MotionEvent") -> None:
        clip, label = self._finish_clip(ev)
        self._backed_up(clip)
        took = _duration(ev.ended - ev.started)
        link = self.notifier.link_for(clip) if clip else None
        if not link:
            log.info("No clip to send for the motion at %s", ev.when)
            return
        if ev.hit_max:
            body = (f"Garage motion from {ev.when} is still going after {took}. {label}: {link}{self._live()} "
                    f"Recording goes on; the next motion text comes after the "
                    f"{self.cfg.motion_text_cooldown_min:g} min pause.")
        else:
            body = f"Garage motion from {ev.when} has stopped ({took}). {label}: {link}{self._live()}"
        self.notifier.alert(body, level=self.cfg.motion_alert_level)

    def _finish_clip(self, ev: "MotionEvent") -> tuple[Path | None, str]:
        """Make the full clip file. Returns it and a label, or (None, "") if no
        video was recorded (camera down)."""
        if ev.first is None:  # recorded straight into the full clip
            return (ev.full, "Full clip") if self._usable(ev.full) else (None, "")
        if ev.rest is None or not self._usable(ev.rest):
            # Motion ended before the split (or nothing after it): the first part is all of it.
            if not self._usable(ev.first):
                return None, ""
            ev.first.replace(ev.full)
            if ev.rest:
                ev.rest.unlink(missing_ok=True)
            return ev.full, "Full clip"
        if not self._usable(ev.first):
            return ev.rest, "Clip"
        try:
            join_clips([ev.first, ev.rest], ev.full)
            ev.rest.unlink(missing_ok=True)
            return ev.full, "Full clip"
        except Exception:
            log.exception("Couldn't join %s and %s; sending the second part", ev.first.name, ev.rest.name)
            return ev.rest, "Rest of the clip (after the first part)"

    # ------------------------------------------------------------------ schedules

    def _schedule_loop(self) -> None:
        """Part retries, part-health texts, the daily check and cleanup. Each job has
        its own error handling, so one that keeps failing can't stop the others.
        The heartbeat runs in its own thread (_heartbeat_loop)."""
        next_prune = 0.0
        next_retry = time.time() + RETRY_SEC
        while not self._stop.is_set():
            now = time.time()
            if now >= next_retry:
                next_retry = now + RETRY_SEC
                self._run_job("part retry", self._retry_failed, now)
            if self.watch_network:
                self._run_job("network", self._check_network, now)
            self._run_job("part health text", self.flush_health)
            self._run_job("daily check", self._daily_check_tick, datetime.now(self.tz))
            if now >= next_prune:
                next_prune = now + 3600
                self._run_job("cleanup", self.storage.prune)
                if self.backup is not None:
                    self._run_job("backup list cleanup", self.backup.compact)
            self._stop.wait(15)

    @staticmethod
    def _run_job(name: str, fn, *args) -> None:
        try:
            fn(*args)
        except Exception:
            log.exception("Scheduled job %r failed", name)

    def _heartbeat_loop(self) -> None:
        """Healthchecks.io ping on its own thread, so a stuck text or a full disk
        can't stop it. If the pings stop, Healthchecks.io tells you the Pi is down."""
        while not self._stop.is_set():
            if self.cfg.healthcheck_url:
                self._heartbeat()
            self._stop.wait(self.cfg.healthcheck_interval_sec)

    # ------------------------------------------------------------------ daily check

    def _load_daily(self) -> dict:
        state = self.storage.load_state()
        daily = state.get("daily")
        if isinstance(daily, dict):
            return daily
        if state.get("daily_sent"):  # written by older versions: that day was done
            return {"date": state["daily_sent"], "queued": list(self.cfg.alert_numbers), "tries": 1}
        return {}

    def _daily_check_tick(self, now_local: datetime) -> None:
        """Send the daily check once the daily time has passed. If Twilio doesn't
        accept it for some numbers, try those numbers again DAILY_RETRY_MIN later,
        up to DAILY_RETRIES more times; numbers already queued aren't sent twice."""
        today = now_local.date().isoformat()
        if self._daily is None:
            self._daily = self._load_daily()
        d = self._daily
        if d.get("date") != today:
            if not daily_check_due(now_local, d.get("date"), self.cfg.daily_check_time):
                return
            d = self._daily = {"date": today, "queued": [], "tries": 0, "next_try": 0.0}
        missing = [n for n in self.cfg.alert_numbers if n not in d["queued"]]
        if not missing or d["tries"] > DAILY_RETRIES or time.time() < d.get("next_try", 0.0):
            return
        d["tries"] += 1
        d["next_try"] = time.time() + DAILY_RETRY_MIN * 60
        queued = self.send_daily_check(missing, email_on_fail=d["tries"] == 1)
        d["queued"].extend(queued)
        still = [n for n in missing if n not in queued]
        if still and d["tries"] > DAILY_RETRIES:
            log.error("Daily check: gave up on %s after %d tries", ", ".join(still), d["tries"])
            self.storage.log_event("daily_check_gave_up", numbers=still, tries=d["tries"])
        elif still:
            log.warning("Daily check not accepted for %s; trying again in %g min",
                        ", ".join(still), DAILY_RETRY_MIN)
        try:
            self.storage.save_state(daily=d)  # kept in memory too, so a bad disk can't cause repeats
            if self.cfg.data_dir != FALLBACK_DATA_DIR:
                self.health.ok("storage")
        except OSError as err:
            self.health.fail("storage", f"can't write to {self.cfg.data_dir} ({explain(err)})")

    def _heartbeat(self) -> None:
        url = self.cfg.healthcheck_url
        if not self.health.all_ok or self.alarm.active:
            url += "/fail"
        try:
            urllib.request.urlopen(url, timeout=10).read()
        except Exception as err:
            log.warning("Heartbeat failed: %s", err)

    # ------------------------------------------------------------------ status

    def status(self) -> dict:
        last = self.temps.last
        temps = [t for ts, t in self.minute_temps if ts >= time.time() - 86400]
        free, total = sysinfo.disk(self.cfg.data_dir)
        since = time.time() - 86400
        events = self.storage.events_since(since)
        return {
            "temp_f": round(last.temp_f, 1) if last else None,
            "humidity": round(last.humidity, 1) if last and last.humidity is not None else None,
            "rate_f_per_min": round(self.temps.rate_f_per_min, 1),
            "low_24h": round(min(temps), 1) if temps else None,
            "high_24h": round(max(temps), 1) if temps else None,
            "sensor_ok": self.sensor_ok,
            "health": [dict(p, since_text=self._fmt_time(p["since"])) for p in self.health.status()],
            "motion_source": self.motion_source(),
            "motion_active": self.motion_active,
            "motion_events_24h": sum(1 for e in events if e["kind"] == "motion"),
            "alarm": self.alarm.status(),
            "cpu_temp_c": sysinfo.cpu_temp_c(),
            "wifi_dbm": sysinfo.wifi_dbm(),
            "throttled": sysinfo.throttled(),
            "uptime": sysinfo.uptime_text(),
            "network": self.network_text(),
            "backup": self.backup.summary() if self.backup is not None else None,
            "disk_free_gb": round(free, 1),
            "disk_total_gb": round(total, 1),
            "high_temp_f": self.cfg.high_temp_f,
            "rise_rate_f_per_min": self.cfg.rise_rate_f_per_min,
        }

    def daily_text(self, s: dict) -> str:
        parts = ["Garage daily check."]
        broken = [p for p in s["health"] if not p["ok"]]
        if broken:
            parts.append("NOT WORKING: " + "; ".join(
                f"{p['label']} since {p['since_text']} ({p['reason']})" for p in broken) + ".")
        else:
            parts.append("All parts working.")
        if s["temp_f"] is not None and s["sensor_ok"]:
            parts.append(f"Temp {s['temp_f']:.0f}°F (24h {s['low_24h']:.0f}-{s['high_24h']:.0f}°F).")
        else:
            parts.append("Temperature sensor NOT reading.")
        if s["humidity"] is not None:
            parts.append(f"Humidity {s['humidity']:.0f}%.")
        parts.append(f"Motion events 24h: {s['motion_events_24h']}.")
        parts.append(f"Disk {s['disk_free_gb']:.0f} of {s['disk_total_gb']:.0f} GB free.")
        if s.get("network"):
            parts.append(s["network"])
        if s.get("backup"):
            parts.append(s["backup"])
        if s["cpu_temp_c"] is not None:
            parts.append(f"Pi CPU {s['cpu_temp_c']:.0f}°C.")
        if s["wifi_dbm"] is not None:
            parts.append(f"WiFi {s['wifi_dbm']:.0f} dBm.")
        if s["throttled"] and s["throttled"] != "0x0":
            parts.append(f"Power/heat warning {s['throttled']}.")
        if s["uptime"]:
            parts.append(f"Up {s['uptime']}.")
        if s["alarm"]["active"]:
            parts.append("ALARM ACTIVE.")
        return " ".join(parts)

    def deliver_daily(self, body: str, picture, numbers: list[str], email_on_fail: bool = True) -> list[str]:
        """Text the daily check; email it only if Twilio didn't take it for some
        number (John's choice: no daily email when the texts go out). Retries pass
        email_on_fail=False so the email isn't sent again. Returns the queued numbers."""
        queued: list[str] = []
        try:
            self.notifier.text(body, picture, numbers=numbers, accepted=queued, email=False)
        finally:
            missed = [n for n in numbers if n not in queued]
            if email_on_fail and missed:
                link = self.notifier.link_for(picture)
                self.notifier.email(f"{body} (Emailed because the text was not accepted for "
                                    f"{len(missed)} of {len(numbers)} number(s).)",
                                    picture, [("Picture", link)] if link else None)
        return queued

    def send_daily_check(self, numbers: list[str] | None = None, email_on_fail: bool = True) -> list[str]:
        """Send the daily check to numbers (default: every alert number). Returns
        the numbers Twilio accepted (queued; delivery isn't confirmed yet)."""
        numbers = list(self.cfg.alert_numbers if numbers is None else numbers)
        s = self.status()
        picture = self.snapshot("daily")
        queued = self.deliver_daily(self.daily_text(s), picture, numbers, email_on_fail)
        self.storage.log_event("daily_check", queued=queued, tried=numbers,
                               **{k: s[k] for k in ("temp_f", "motion_events_24h")})
        return queued
