from garagecam.temperature import Reading, TempMonitor, slope_per_min


def feed(mon, temps, start=0.0, step=2.0):
    events = []
    for i, t in enumerate(temps):
        events += mon.add(Reading(start + i * step, t))
    return events


def kinds(events):
    return [e.kind for e in events]


def test_slope():
    assert abs(slope_per_min([(0, 70), (60, 85)]) - 15) < 1e-9
    assert slope_per_min([(0, 70)]) == 0


def test_high_needs_two_readings_and_latches():
    mon = TempMonitor(rise_rate_f_per_min=1000)
    assert kinds(feed(mon, [149, 151])) == []  # one high reading is not enough
    ev = feed(mon, [152, 153, 154], start=10)
    assert kinds(ev) == ["high"] and ev[0].escalate
    # stays latched until it drops 10° below the limit
    assert kinds(feed(mon, [145, 151, 152], start=20)) == []
    assert kinds(feed(mon, [139, 151, 152], start=30)) == ["high"]


def test_single_spike_is_ignored():
    mon = TempMonitor()
    temps = [70.0] * 40
    temps[30] = 200.0  # one bad read
    assert kinds(feed(mon, temps)) == []


def test_rapid_rise():
    mon = TempMonitor()
    # 0.6°F every 2 s = 18°F/min, well below 150
    ev = feed(mon, [70 + 0.6 * i for i in range(40)])
    assert kinds(ev) == ["rapid_rise"]
    assert ev[0].escalate and ev[0].rate_f_per_min >= 15


def test_slow_rise_is_fine():
    mon = TempMonitor()
    assert kinds(feed(mon, [70 + 0.3 * i for i in range(60)])) == []  # 9°F/min


def test_low_alert_optional():
    assert kinds(feed(TempMonitor(), [20, 20, 20])) == []
    ev = feed(TempMonitor(low_temp_f=35), [40, 34, 33])
    assert kinds(ev) == ["low"] and not ev[0].escalate


def test_sensor_fail_then_recover():
    mon = TempMonitor(sensor_fail_count=3)
    err = OSError("i2c")
    assert mon.read_failed(err) == [] and mon.read_failed(err) == []
    assert kinds(mon.read_failed(err)) == ["sensor_fail"]
    assert mon.read_failed(err) == []
    assert kinds(mon.add(Reading(0, 70))) == ["sensor_ok"]
