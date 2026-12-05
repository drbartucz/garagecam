"""Temperature sensors and the alert logic that watches their readings.

The alert logic (TempMonitor) is pure Python with no hardware, so it is unit tested.
"""

from __future__ import annotations

import logging
import math
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)


def c_to_f(c: float) -> float:
    return c * 9.0 / 5.0 + 32.0


@dataclass
class Reading:
    ts: float
    temp_f: float
    humidity: float | None = None


@dataclass
class TempEvent:
    kind: str  # high | rapid_rise | low | sensor_fail | sensor_ok
    temp_f: float | None
    rate_f_per_min: float | None
    message: str
    escalate: bool  # True = voice calls + siren, False = text only


# --------------------------------------------------------------------------- sensors


class Sensor:
    def read(self) -> Reading:  # pragma: no cover - interface
        raise NotImplementedError


class BME280Sensor(Sensor):
    def __init__(self, address: int | None = None):
        import board  # adafruit-blinka
        from adafruit_bme280 import basic as adafruit_bme280

        i2c = board.I2C()
        # Adafruit boards default to 0x77, many generic boards use 0x76.
        if address is not None:
            self._dev = adafruit_bme280.Adafruit_BME280_I2C(i2c, address=address)
        else:
            try:
                self._dev = adafruit_bme280.Adafruit_BME280_I2C(i2c, address=0x77)
            except (ValueError, RuntimeError, OSError):
                self._dev = adafruit_bme280.Adafruit_BME280_I2C(i2c, address=0x76)

    def read(self) -> Reading:
        return Reading(time.time(), c_to_f(self._dev.temperature), self._dev.relative_humidity)


class SHT31Sensor(Sensor):
    def __init__(self, address: int | None = None):
        import adafruit_sht31d
        import board

        i2c = board.I2C()
        self._dev = adafruit_sht31d.SHT31D(i2c, address=address or 0x44)

    def read(self) -> Reading:
        return Reading(time.time(), c_to_f(self._dev.temperature), self._dev.relative_humidity)


class SimSensor(Sensor):
    """Fake sensor for testing off the Pi.

    Write a number to <data_dir>/sim_temp_f to force a reading, e.g. 155 to test the
    high temperature alarm. Delete the file to go back to a gentle ~70°F wave.
    """

    def __init__(self, data_dir: Path):
        self._override = Path(data_dir) / "sim_temp_f"

    def read(self) -> Reading:
        now = time.time()
        try:
            temp = float(self._override.read_text().strip())
        except (OSError, ValueError):
            temp = 70.0 + 5.0 * math.sin(now / 600.0)
        return Reading(now, temp, 40.0)


def make_sensor(kind: str, address: int | None, data_dir: Path) -> Sensor:
    if kind == "bme280":
        return BME280Sensor(address)
    if kind == "sht31":
        return SHT31Sensor(address)
    return SimSensor(data_dir)


# --------------------------------------------------------------------------- alert logic


def slope_per_min(samples: list[tuple[float, float]]) -> float:
    """Least-squares slope of (seconds, °F) samples, in °F per minute."""
    n = len(samples)
    if n < 2:
        return 0.0
    mean_t = sum(t for t, _ in samples) / n
    mean_v = sum(v for _, v in samples) / n
    num = sum((t - mean_t) * (v - mean_v) for t, v in samples)
    den = sum((t - mean_t) ** 2 for t, _ in samples)
    if den == 0:
        return 0.0
    return num / den * 60.0


class TempMonitor:
    """Turns readings into alert events.

    * high: two readings in a row at or above high_temp_f. Re-arms after the
      temperature falls high_temp_reset_f below the threshold.
    * rapid_rise: the least-squares slope over the last rise_window_sec is at or
      above rise_rate_f_per_min. A fitted slope over the window, rather than two
      points, keeps one noisy reading from setting it off. Re-arms once the rate
      falls below half the threshold.
    * low: optional freeze alert, text only.
    * sensor_fail: sensor_fail_count failed reads in a row, text only.
    """

    def __init__(
        self,
        high_temp_f: float = 150.0,
        high_temp_reset_f: float = 10.0,
        rise_rate_f_per_min: float = 15.0,
        rise_window_sec: float = 60.0,
        low_temp_f: float | None = None,
        sensor_fail_count: int = 15,
    ):
        self.high_temp_f = high_temp_f
        self.high_temp_reset_f = high_temp_reset_f
        self.rise_rate = rise_rate_f_per_min
        self.rise_window = rise_window_sec
        self.low_temp_f = low_temp_f
        self.sensor_fail_count = sensor_fail_count

        self._window: deque[tuple[float, float]] = deque()
        self._recent: deque[float] = deque(maxlen=3)
        self._consecutive_high = 0
        self._high_latched = False
        self._rise_latched = False
        self._low_latched = False
        self._fail_streak = 0
        self._fail_latched = False
        self.last: Reading | None = None
        self.rate_f_per_min = 0.0

    def add(self, reading: Reading) -> list[TempEvent]:
        events: list[TempEvent] = []
        if self._fail_latched:
            self._fail_latched = False
            events.append(TempEvent("sensor_ok", reading.temp_f, None,
                                    f"Garage temperature sensor is reading again: {reading.temp_f:.1f}°F.", False))
        self._fail_streak = 0
        self.last = reading
        t, temp = reading.ts, reading.temp_f

        # High temperature
        if temp >= self.high_temp_f:
            self._consecutive_high += 1
        else:
            self._consecutive_high = 0
        if not self._high_latched and self._consecutive_high >= 2:
            self._high_latched = True
            events.append(TempEvent(
                "high", temp, None,
                f"GARAGE HIGH TEMPERATURE: {temp:.0f}°F (limit {self.high_temp_f:.0f}°F).",
                True))
        elif self._high_latched and temp < self.high_temp_f - self.high_temp_reset_f:
            self._high_latched = False

        # Rapid rise, on a 3-reading median so one bad read can't fake a jump
        self._recent.append(temp)
        self._window.append((t, sorted(self._recent)[len(self._recent) // 2]))
        while self._window and t - self._window[0][0] > self.rise_window:
            self._window.popleft()
        span = self._window[-1][0] - self._window[0][0] if self._window else 0
        if len(self._window) >= 5 and span >= self.rise_window * 0.5:
            self.rate_f_per_min = slope_per_min(list(self._window))
        else:
            self.rate_f_per_min = 0.0
        if not self._rise_latched and self.rate_f_per_min >= self.rise_rate:
            self._rise_latched = True
            events.append(TempEvent(
                "rapid_rise", temp, self.rate_f_per_min,
                f"GARAGE TEMPERATURE RISING FAST: {self.rate_f_per_min:.0f}°F per minute, now {temp:.0f}°F.",
                True))
        elif self._rise_latched and self.rate_f_per_min < self.rise_rate / 2:
            self._rise_latched = False

        # Optional freeze alert
        if self.low_temp_f is not None:
            if not self._low_latched and temp <= self.low_temp_f:
                self._low_latched = True
                events.append(TempEvent(
                    "low", temp, None,
                    f"Garage is cold: {temp:.0f}°F (limit {self.low_temp_f:.0f}°F).", False))
            elif self._low_latched and temp > self.low_temp_f + 5:
                self._low_latched = False
        return events

    def read_failed(self, error: Exception) -> list[TempEvent]:
        self._fail_streak += 1
        if not self._fail_latched and self._fail_streak >= self.sensor_fail_count:
            self._fail_latched = True
            return [TempEvent("sensor_fail", None, None,
                              f"Garage temperature sensor has stopped reading ({error}). "
                              "Check the wiring.", False)]
        return []
