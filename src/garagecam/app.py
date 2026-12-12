"""Wires the parts together and runs the background loops."""

from __future__ import annotations

import logging
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime
from zoneinfo import ZoneInfo

from . import sysinfo
from .alarm import AlarmManager
from .camera import MotionDetector, make_camera
from .config import Config
from .gpio import PIR, Siren
from .notify import Notifier
from .storage import Storage
from .temperature import TempMonitor, make_sensor

log = logging.getLogger(__name__)


def daily_check_due(now_local: datetime, last_sent_date: str | None, hhmm: str) -> bool:
    """True once the daily time has passed today and today's check has not gone out.
    A Pi that was off at noon sends it when it comes back, the same day."""
    hour, minute = (int(x) for x in hhmm.split(":"))
    target = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return now_local >= target and last_sent_date != now_local.date().isoformat()


class GarageCam:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.tz = ZoneInfo(cfg.timezone)
        self.storage = Storage(cfg.data_dir, cfg.retention_days, cfg.min_free_gb)
        self.notifier = Notifier(cfg, cfg.data_dir)
        self.siren = Siren(cfg.siren_enabled, cfg.siren_gpio, cfg.siren_active_high, cfg.siren_max_sec, cfg.simulate)
        self.alarm = AlarmManager(cfg, self.notifier, self.siren, self.storage.log_event)
        self.sensor = make_sensor(cfg.temp_sensor, cfg.temp_i2c_address, cfg.data_dir)
        self.temps = TempMonitor(cfg.high_temp_f, cfg.high_temp_reset_f, cfg.rise_rate_f_per_min,
                                 cfg.rise_window_sec, cfg.low_temp_f, cfg.sensor_fail_count)
        self.camera = make_camera(cfg)
        self.pir = PIR(cfg.pir_gpio, cfg.simulate) if cfg.motion_source != "camera" else None
        self.motion = MotionDetector(cfg.motion_pixel_threshold, cfg.motion_area_pct)

        self.minute_temps: deque[tuple[float, float]] = deque(maxlen=24 * 60)
        self.sensor_ok = True
        self.motion_active = False
        self.last_motion_text = 0.0
        self.started = time.time()
        self._stop = threading.Event()

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        self.camera.start()
        for target, name in ((self._temp_loop, "temperature"), (self._motion_loop, "motion"),
                             (self._schedule_loop, "schedule")):
            threading.Thread(target=target, name=name, daemon=True).start()
        self.storage.log_event("started")
        log.info("garagecam running")

    def stop(self) -> None:
        self._stop.set()
        self.siren.off()
        self.camera.stop()

    def snapshot(self, kind: str):
        try:
            return self.camera.snapshot(self.storage.snapshot_path(kind))
        except Exception:
            log.exception("Snapshot failed")
            return None

    # ------------------------------------------------------------------ temperature

    def _temp_loop(self) -> None:
        last_logged_minute = None
        while not self._stop.is_set():
            try:
                reading = self.sensor.read()
                events = self.temps.add(reading)
                self.sensor_ok = True
                minute = int(reading.ts // 60)
                if minute != last_logged_minute:
                    last_logged_minute = minute
                    self.minute_temps.append((reading.ts, reading.temp_f))
                    self.storage.log_temp(reading.temp_f, reading.humidity)
            except Exception as err:  # sensor unplugged, I2C glitch, ...
                log.warning("Temperature read failed: %s", err)
                self.sensor_ok = False
                events = self.temps.read_failed(err)
            for ev in events:
                self._handle_temp_event(ev)
            self._stop.wait(self.cfg.temp_poll_sec)

    def _handle_temp_event(self, ev) -> None:
        log.warning("Temperature event %s: %s", ev.kind, ev.message)
        self.storage.log_event("temperature", type=ev.kind, temp_f=ev.temp_f, rate=ev.rate_f_per_min)
        picture = self.snapshot(ev.kind)
        if ev.escalate:
            self.alarm.trigger(ev.kind, ev.message, picture)
        else:
            self.notifier.text(ev.message, picture)

    # ------------------------------------------------------------------ motion

    def _motion_now(self) -> bool:
        cam = False
        if self.cfg.motion_source != "pir":
            cam = self.motion.update(self.camera.motion_frame())
        pir = self.pir.active() if self.pir else False
        return {"camera": cam, "pir": pir, "either": cam or pir, "both": cam and pir}[self.cfg.motion_source]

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
                        clip = self.storage.clip_path()
                        self.camera.start_clip(clip)
                        self._on_motion_start(clip)
                elif self.motion_active and now - last_seen > self.cfg.clip_post_sec:
                    self._end_clip()
                if self.motion_active and now - clip_started > self.cfg.clip_max_sec:
                    self._end_clip()  # a new clip starts if motion is still going
            except Exception:
                log.exception("Motion loop error")
                self._stop.wait(5)
            self._stop.wait(0.2)

    def _end_clip(self) -> None:
        self.camera.stop_clip()
        self.motion_active = False

    def _on_motion_start(self, clip) -> None:
        self.storage.log_event("motion", clip=str(clip.relative_to(self.cfg.data_dir)))
        if time.time() - self.last_motion_text < self.cfg.motion_text_cooldown_min * 60:
            return
        self.last_motion_text = time.time()
        when = f"{datetime.now(self.tz):%I:%M %p}".lstrip("0")
        picture = self.snapshot("motion")
        body = f"Motion in the garage at {when}. Clip saved. Live: {self.cfg.public_base_url or 'n/a'}"
        if self.cfg.siren_enabled:
            body += " Reply SIREN to sound the siren."
        threading.Thread(
            target=self.notifier.text,
            args=(body, picture),
            daemon=True,
        ).start()

    # ------------------------------------------------------------------ schedules

    def _schedule_loop(self) -> None:
        next_beat = next_prune = 0.0
        while not self._stop.is_set():
            now = time.time()
            try:
                state = self.storage.load_state()
                now_local = datetime.now(self.tz)
                if daily_check_due(now_local, state.get("daily_sent"), self.cfg.daily_check_time):
                    self.storage.save_state(daily_sent=now_local.date().isoformat())
                    self.send_daily_check()
                if self.cfg.healthcheck_url and now >= next_beat:
                    next_beat = now + self.cfg.healthcheck_interval_sec
                    self._heartbeat()
                if now >= next_prune:
                    next_prune = now + 3600
                    self.storage.prune()
            except Exception:
                log.exception("Schedule loop error")
            self._stop.wait(15)

    def _heartbeat(self) -> None:
        url = self.cfg.healthcheck_url
        if not self.sensor_ok or self.alarm.active:
            url += "/fail"
        try:
            urllib.request.urlopen(url, timeout=10).read()
        except Exception as err:
            log.warning("Heartbeat failed: %s", err)

    # ------------------------------------------------------------------ status

    def status(self) -> dict:
        last = self.temps.last
        temps = [t for _, t in self.minute_temps]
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
            "motion_active": self.motion_active,
            "motion_events_24h": sum(1 for e in events if e["kind"] == "motion"),
            "alarm": self.alarm.status(),
            "cpu_temp_c": sysinfo.cpu_temp_c(),
            "wifi_dbm": sysinfo.wifi_dbm(),
            "throttled": sysinfo.throttled(),
            "uptime": sysinfo.uptime_text(),
            "disk_free_gb": round(free, 1),
            "disk_total_gb": round(total, 1),
            "high_temp_f": self.cfg.high_temp_f,
            "rise_rate_f_per_min": self.cfg.rise_rate_f_per_min,
        }

    def daily_text(self, s: dict) -> str:
        parts = ["Garage daily check."]
        if s["temp_f"] is not None:
            parts.append(f"Temp {s['temp_f']:.0f}°F (24h {s['low_24h']:.0f}-{s['high_24h']:.0f}°F).")
        else:
            parts.append("Temperature sensor NOT reading.")
        if s["humidity"] is not None:
            parts.append(f"Humidity {s['humidity']:.0f}%.")
        parts.append(f"Motion events 24h: {s['motion_events_24h']}.")
        parts.append(f"Disk {s['disk_free_gb']:.0f} of {s['disk_total_gb']:.0f} GB free.")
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

    def send_daily_check(self) -> None:
        s = self.status()
        picture = self.snapshot("daily")
        self.notifier.text(self.daily_text(s), picture)
        self.storage.log_event("daily_check", **{k: s[k] for k in ("temp_f", "motion_events_24h")})
