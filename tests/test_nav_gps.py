"""GpsFeed: real fixes update the vehicle, no fix falls back to the simulator with a badge."""
from __future__ import annotations

import asyncio
import functools
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pytest

from cabin.config import Settings
from cabin.nav.gps import GpsFeed
from cabin.tools import Vehicle

GPX = """<?xml version="1.0"?><gpx version="1.1"><trk><trkseg>
<trkpt lat="10.8000" lon="78.7000"><time>2026-01-01T00:00:00Z</time></trkpt>
<trkpt lat="10.8010" lon="78.7000"><time>2026-01-01T00:00:01Z</time></trkpt>
<trkpt lat="10.8020" lon="78.7000"><time>2026-01-01T00:00:02Z</time></trkpt>
</trkseg></trk></gpx>"""


@pytest.fixture(autouse=True)
def _own_data_dir(tmp_path, monkeypatch):
    """Each feed starts cold: no last-known fix from an earlier test."""
    monkeypatch.setenv("NOVA_CABIN_DATA", str(tmp_path))


def test_last_fix_is_remembered_across_starts(tmp_path):
    from cabin.nav.gps import _load_last_fix, _save_last_fix
    path = tmp_path / "last_fix.json"
    assert _load_last_fix(path) is None
    _save_last_fix(path, 10.9123456, 78.7012345)
    assert _load_last_fix(path) == (10.912346, 78.701234)
    v = Vehicle(name="t", lat=37.0, lon=-122.0, place="x", battery_pct=80, range_full_mi=300, cabin_temp_f=70)
    feed = GpsFeed(Settings.load(tmp_path / "none.env"), v, lambda k, val: None, spec="gpsd")
    assert (v.lat, v.lon) == (10.912346, 78.701234) and v.place == ""
    feed._to_sim()
    assert (v.lat, v.lon) == (10.912346, 78.701234)
    assert v.fix_state == "last"


def arun(fn):
    @functools.wraps(fn)
    def wrapper(*a, **k):
        return asyncio.run(fn(*a, **k))
    return wrapper


def vehicle() -> Vehicle:
    return Vehicle(name="t", lat=37.0, lon=-122.0, place="x", battery_pct=80, range_full_mi=300, cabin_temp_f=70)


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    async def sleep(self, dt):
        self.t += dt
        await asyncio.sleep(0)


@arun
async def test_gps_no_fix_falls_back_with_badge():
    clock, events, v = FakeClock(), [], vehicle()

    async def opener(spec):
        async def silent():
            while True:
                await asyncio.sleep(3600)
                yield False
        return "fake", silent()

    cfg = Settings({"GPS_FIX_TIMEOUT_S": "30"})
    feed = GpsFeed(cfg, v, lambda k, p: events.append((k, p)), spec="gpsd", opener=opener,
                   clock=clock, sleep=clock.sleep)
    feed.start()
    assert v.fix_state == "no_fix"
    for _ in range(300):
        await asyncio.sleep(0)
    assert v.fix_state == "sim"
    assert clock.t >= 30
    gps = [p for k, p in events if k == "gps"]
    assert gps[-1]["badge"] == "Simulated position"
    assert (v.lat, v.lon) == (37.0, -122.0)
    await feed.stop()


@arun
async def test_a_coarse_fix_does_not_leave_the_simulated_place():
    from driveos.nav.gps import GpsFix
    v = vehicle()

    async def opener(_spec):
        async def one():
            yield GpsFix(1.0, 2.0, 0.0, None, accuracy_m=5000.0)
            await asyncio.sleep(3600)
        return "gpsd", one()

    feed = GpsFeed(Settings({}), v, lambda *_a: None, spec="gpsd", opener=opener)
    feed.start()
    for _ in range(40):
        await asyncio.sleep(0)
    await feed.stop()
    assert v.fix_state != "fix"
    assert (v.lat, v.lon) == (37.0, -122.0)


@arun
async def test_gps_replay_updates_vehicle(tmp_path):
    from driveos.nav.gps import open_source
    f = tmp_path / "d.gpx"
    f.write_text(GPX)
    events, v = [], vehicle()
    feed = GpsFeed(Settings({}), v, lambda k, p: events.append((k, p)), spec=f"replay:{f}@50",
                   opener=open_source)
    feed.start()
    for _ in range(200):
        if v.fix_state == "fix" and v.lat > 10.8015:
            break
        await asyncio.sleep(0.02)
    await feed.stop()
    assert v.fix_state == "fix"
    assert abs(v.lon - 78.7) < 1e-6 and 10.8 < v.lat < 10.81
    assert v.heading < 1 or v.heading > 359
    gps = [p for k, p in events if k == "gps"]
    assert gps[-1]["fix_state"] == "fix" and gps[-1]["badge"] == "Live GPS"
    assert any(k == "vehicle" for k, _ in events)


@arun
async def test_auto_tries_gpsd_then_serial():
    tried, v = [], vehicle()

    async def opener(spec):
        tried.append(spec)
        if spec == "gpsd":
            raise ConnectionRefusedError("no gpsd")

        async def one():
            from driveos.nav.gps import GpsFix
            yield GpsFix(10.8, 78.7, 0.0, None)
            await asyncio.sleep(3600)
        return "GPS ttyUSB0", one()

    events = []
    feed = GpsFeed(Settings({}), v, lambda k, p: events.append((k, p)), spec="auto", opener=opener)
    feed.start()
    for _ in range(100):
        if v.fix_state == "fix":
            break
        await asyncio.sleep(0.01)
    await feed.stop()
    assert tried == ["gpsd", "serial:/dev/ttyUSB0@9600"]
    assert v.fix_state == "fix" and feed.source == "GPS ttyUSB0"
    assert any(k == "gps" and p["fix_state"] == "fix" for k, p in events)


@arun
async def test_sim_spec_never_opens_a_source():
    v = vehicle()
    feed = GpsFeed(Settings({}), v, lambda k, p: None, spec="sim")
    feed.start()
    assert v.fix_state == "sim"
    await feed.stop()


@arun
async def test_throttle_flushes_last_fix():
    from driveos.nav.gps import GpsFix
    clock, events, v = FakeClock(), [], vehicle()
    lats = [10.80 + i * 1e-4 for i in range(5)]

    async def opener(spec):
        async def burst():
            for lat in lats:
                yield GpsFix(lat, 78.7, 5.0, 0.0)
                clock.t += 0.04
                await asyncio.sleep(0)
            await asyncio.sleep(3600)
        return "fake", burst()

    feed = GpsFeed(Settings({}), v, lambda k, p: events.append((k, p)), spec="gpsd", opener=opener,
                   clock=clock, sleep=clock.sleep)
    feed.start()
    for _ in range(12):
        await asyncio.sleep(0)
    await feed.stop()
    gps = [p for k, p in events if k == "gps"]
    assert gps[-1]["lat"] == lats[-1]
    assert len(gps) < 5


@arun
async def test_returns_to_live_after_sim():
    from driveos.nav.gps import GpsFix
    clock, events, v = FakeClock(), [], vehicle()
    go = asyncio.Event()

    async def opener(spec):
        async def late():
            await go.wait()
            yield GpsFix(10.8, 78.7, 0.0, None)
            await asyncio.sleep(3600)
        return "fake", late()

    feed = GpsFeed(Settings({"GPS_FIX_TIMEOUT_S": "30"}), v, lambda k, p: events.append((k, p)), spec="gpsd",
                   opener=opener, clock=clock, sleep=clock.sleep)
    feed.start()
    for _ in range(300):
        await asyncio.sleep(0)
    assert v.fix_state == "sim"
    go.set()
    for _ in range(10):
        await asyncio.sleep(0)
    await feed.stop()
    assert v.fix_state == "fix"
    gps = [p for k, p in events if k == "gps"]
    assert gps[-1]["badge"] == "Live GPS"


@arun
async def test_stop_is_idempotent():
    feed = GpsFeed(Settings({}), vehicle(), lambda k, p: None, spec="sim")
    feed.start()
    await feed.stop()
    await feed.stop()


def test_lost_fix_keeps_the_puck_in_place(tmp_path):
    v = Vehicle(name="t", lat=37.0, lon=-122.0, place="x", battery_pct=80, range_full_mi=300, cabin_temp_f=70)
    feed = GpsFeed(Settings.load(tmp_path / "none.env"), v, lambda k, val: None, spec="gpsd")
    feed._last_fix = 1.0
    v.lat, v.lon = 10.91, 78.70
    feed._to_sim()
    assert (v.lat, v.lon) == (10.91, 78.70)
    assert v.fix_state == "last"


async def _spin(n=60):
    for _ in range(n):
        await asyncio.sleep(0)


def _fix_opener(tried):
    from driveos.nav.gps import GpsFix

    async def opener(spec):
        tried.append(spec)

        async def one():
            yield GpsFix(10.8, 78.7, 0.0, None)
            await asyncio.sleep(3600)
        return "gpsd", one()
    return opener


@arun
async def test_turning_gps_off_goes_to_sim_cancels_sources_and_does_not_retry():
    tried, events, v = [], [], vehicle()
    feed = GpsFeed(Settings({}), v, lambda k, p: events.append((k, p)), spec="gpsd", opener=_fix_opener(tried))
    feed.start()
    await _spin()
    assert v.fix_state == "fix" and (v.lat, v.lon) == (10.8, 78.7)
    await feed.set_enabled(False)
    assert v.fix_state == "sim" and (v.lat, v.lon) == (37.0, -122.0)
    gps = [p for k, p in events if k == "gps"][-1]
    assert gps["enabled"] is False and gps["badge"] == "GPS off - simulated position"
    assert all(t.done() for t in [feed._cons] if t) and feed._tasks == []
    await _spin()
    assert tried == ["gpsd"]


@arun
async def test_turning_gps_on_restarts_the_sources():
    tried, v = [], vehicle()
    feed = GpsFeed(Settings({}), v, lambda *_a: None, spec="gpsd", opener=_fix_opener(tried))
    feed.start()
    await _spin()
    await feed.set_enabled(False)
    await feed.set_enabled(True)
    assert v.fix_state == "no_fix"
    await _spin()
    assert v.fix_state == "fix" and tried == ["gpsd", "gpsd"]
    await feed.stop()


@arun
async def test_gps_choice_persists_across_feeds():
    tried, v = [], vehicle()
    feed = GpsFeed(Settings({}), v, lambda *_a: None, spec="gpsd", opener=_fix_opener(tried))
    feed.start()
    await feed.set_enabled(False)
    again = GpsFeed(Settings({}), vehicle(), lambda *_a: None, spec="gpsd", opener=_fix_opener(tried))
    assert again.enabled is False
    again.start()
    await _spin()
    assert again.vehicle.fix_state == "sim" and tried == []
    await again.set_enabled(True)
    third = GpsFeed(Settings({}), vehicle(), lambda *_a: None, spec="gpsd", opener=_fix_opener(tried))
    assert third.enabled is True
    await again.stop()


@arun
async def test_sim_spec_ignores_the_toggle():
    v = vehicle()
    feed = GpsFeed(Settings({}), v, lambda *_a: None, spec="sim")
    feed.start()
    await feed.set_enabled(False)
    await feed.set_enabled(True)
    assert v.fix_state == "sim"
    assert not (feed._pref.exists())


@arun
async def test_auto_stays_on_gpsd_when_it_is_up_but_has_no_fix():
    clock, tried, v = FakeClock(), [], vehicle()

    async def opener(spec):
        tried.append(spec)

        async def silent():
            while True:
                await asyncio.sleep(3600)
                yield False
        return "gpsd", silent()

    feed = GpsFeed(Settings({"GPS_FIX_TIMEOUT_S": "30"}), v, lambda *_a: None, spec="auto", opener=opener,
                   clock=clock, sleep=clock.sleep)
    feed.start()
    await _spin(600)
    assert clock.t > 60
    assert v.fix_state == "sim"
    await feed.stop()
    assert set(tried) == {"gpsd"}


@arun
async def test_auto_tries_serial_when_gpsd_is_unreachable():
    tried, v = [], vehicle()

    async def opener(spec):
        tried.append(spec)
        if spec == "gpsd":
            raise ConnectionRefusedError("no gpsd")
        return "GPS ttyUSB0", _one_fix()

    feed = GpsFeed(Settings({}), v, lambda *_a: None, spec="auto", opener=opener)
    feed.start()
    await _spin()
    await feed.stop()
    assert tried[:2] == ["gpsd", "serial:/dev/ttyUSB0@9600"]


async def _one_fix():
    from driveos.nav.gps import GpsFix
    yield GpsFix(10.8, 78.7, 0.0, None)
    await asyncio.sleep(3600)


# ── stationary detection and position hold ──
import math
import random
from dataclasses import dataclass

from driveos.nav.gps import GpsFix

KMH = 1 / 3.6
LAT0, LON0 = 10.8000, 78.7000
M_LAT = 1 / 111_320.0
M_LON = 1 / (111_320.0 * math.cos(math.radians(LAT0)))


@dataclass(frozen=True)
class EpsFix(GpsFix):
    eps: float | None = None


def _metres(lat, lon):
    return math.hypot((lat - LAT0) / M_LAT, (lon - LON0) / M_LON)


def _feed(cfg=None):
    clock = FakeClock()
    v = vehicle()
    feed = GpsFeed(Settings(cfg or {}), v, lambda k, p: None, spec="gpsd", clock=clock, sleep=clock.sleep)
    return feed, v, clock


def _push(feed, clock, fix):
    clock.t += 1.0
    feed._on_fix(fix)


def _parked(rng, n, spikes, eps=None, jitter=25.0):
    for _ in range(n):
        spd = (rng.uniform(0, 20) if rng.random() < spikes else rng.uniform(0, 2)) * KMH
        lat = LAT0 + rng.uniform(-jitter, jitter) * M_LAT
        lon = LON0 + rng.uniform(-jitter, jitter) * M_LON
        if eps is None:
            yield GpsFix(lat, lon, spd, None, accuracy_m=25.0)
        else:
            yield EpsFix(lat, lon, spd, None, accuracy_m=25.0, eps=eps)


def test_noisy_stationary_reports_zero_speed_park_and_a_held_position():
    rng = random.Random(7)
    feed, v, clock = _feed()
    for fix in _parked(rng, 200, spikes=0.2):
        _push(feed, clock, fix)
        assert v.speed_mps == 0.0 and feed.gear == "P"
        if clock.t >= 20:
            assert _metres(v.lat, v.lon) < 15.0


def test_speed_error_larger_than_speed_forces_stationary_even_with_wild_speeds():
    rng = random.Random(3)
    feed, v, clock = _feed()
    for fix in _parked(rng, 200, spikes=1.0, eps=195 * KMH):
        _push(feed, clock, fix)
        assert v.speed_mps == 0.0 and feed.gear == "P"
        if clock.t >= 20:
            assert _metres(v.lat, v.lon) < 15.0


def _drive(feed, clock, n, kmh, lat0=LAT0):
    out = []
    for i in range(n):
        lat = lat0 + (i + 1) * kmh * KMH * M_LAT
        _push(feed, clock, GpsFix(lat, LON0, kmh * KMH, 0.0, accuracy_m=5.0))
        out.append((feed.vehicle.lat, feed.vehicle.speed_mps))
    return out


def test_a_real_drive_passes_through_within_three_fixes_and_gear_goes_to_drive():
    feed, _v, clock = _feed()
    for _ in range(6):
        _push(feed, clock, GpsFix(LAT0, LON0, 0.0, None, accuracy_m=5.0))
    assert feed._still.stationary
    out = _drive(feed, clock, 8, 40.0)
    lat3, spd3 = out[2]
    assert spd3 == pytest.approx(40 * KMH)
    assert lat3 == pytest.approx(LAT0 + 3 * 40 * KMH * M_LAT)
    assert not feed._still.stationary
    assert feed.gear == "D"


def test_stop_go_stop_hysteresis():
    feed, v, clock = _feed()
    _drive(feed, clock, 10, 30.0)
    assert not feed._still.stationary
    # one low sample while moving does not stop the car
    _push(feed, clock, GpsFix(LAT0 + 0.001, LON0, 0.0, 0.0, accuracy_m=5.0))
    assert not feed._still.stationary and v.speed_mps > 0
    for _ in range(8):
        _push(feed, clock, GpsFix(LAT0 + 0.001, LON0, 0.1 * KMH, 0.0, accuracy_m=5.0))
    assert feed._still.stationary and v.speed_mps == 0.0
    # one spike while stopped does not start it
    _push(feed, clock, GpsFix(LAT0 + 0.001, LON0, 30 * KMH, 0.0, accuracy_m=5.0))
    assert feed._still.stationary and v.speed_mps == 0.0
    _drive(feed, clock, 4, 30.0, lat0=LAT0 + 0.001)
    assert not feed._still.stationary and v.speed_mps > 0
    for _ in range(10):
        _push(feed, clock, GpsFix(LAT0 + 0.002, LON0, 0.0, 0.0, accuracy_m=5.0))
    assert feed._still.stationary and feed.gear == "P"


def test_gear_does_not_flip_on_a_single_sample():
    from driveos.nav.gps import GearInference
    g = GearInference()
    t = 0.0
    for spd in (0, 0, 9.0, 0, 0, 0):
        t += 1.0
        assert g.update(spd, t) == "P"
    for spd in (9.0, 9.0, 9.0):
        t += 1.0
        g.update(spd, t)
    assert g.gear == "D"
    t += 1.0
    assert g.update(0.0, t) == "D"


def test_held_position_follows_a_real_relocation_beyond_the_limit():
    feed, v, clock = _feed()
    for _ in range(10):
        _push(feed, clock, GpsFix(LAT0, LON0, 0.0, None, accuracy_m=5.0))
    far = LAT0 + 100 * M_LAT
    for _ in range(40):
        _push(feed, clock, GpsFix(far, LON0, 0.0, None, accuracy_m=5.0))
    assert abs(v.lat - far) / M_LAT < 15.0


def test_fix_without_speed_and_the_sim_feed_pass_through():
    feed, v, clock = _feed()
    _push(feed, clock, GpsFix(LAT0 + 0.0003, LON0, None, None, accuracy_m=5.0))
    assert v.lat == LAT0 + 0.0003
    sim = GpsFeed(Settings({}), vehicle(), lambda k, p: None, spec="sim")
    sim.start()
    assert sim.vehicle.fix_state == "sim" and (sim.vehicle.lat, sim.vehicle.lon) == (37.0, -122.0)


def test_cold_start_spike_is_zeroed_from_the_first_fix():
    feed, v, clock = _feed()
    _push(feed, clock, GpsFix(LAT0, LON0, 20 * KMH, None, accuracy_m=25.0))
    assert v.speed_mps == 0.0 and (v.lat, v.lon) == (LAT0, LON0)
    feed._still.reset()
    _push(feed, clock, GpsFix(LAT0, LON0, 15 * KMH, None, accuracy_m=25.0))
    assert v.speed_mps == 0.0


def test_weak_accuracy_needs_five_fast_fixes_to_leave_stationary():
    feed, v, clock = _feed()
    for i in range(4):
        _push(feed, clock, GpsFix(LAT0 + i * 1e-3, LON0, 40 * KMH, 0.0, accuracy_m=25.0))
        assert v.speed_mps == 0.0
    _push(feed, clock, GpsFix(LAT0 + 5e-3, LON0, 40 * KMH, 0.0, accuracy_m=25.0))
    assert v.speed_mps == pytest.approx(40 * KMH)


def test_a_fix_without_speed_keeps_the_hold():
    feed, v, clock = _feed()
    for _ in range(12):
        _push(feed, clock, GpsFix(LAT0, LON0, 0.0, None, accuracy_m=5.0))
    _push(feed, clock, GpsFix(LAT0 + 20 * M_LAT, LON0, None, None, accuracy_m=5.0))
    assert feed._still.stationary and _metres(v.lat, v.lon) < 1.0


def test_parked_car_with_wild_speeds_and_weak_accuracy_stays_parked():
    rng = random.Random(11)
    feed, v, clock = _feed()
    moving = 0
    for i in range(300):
        _push(feed, clock, GpsFix(LAT0 + rng.uniform(-25, 25) * M_LAT, LON0 + rng.uniform(-25, 25) * M_LON,
                                  rng.uniform(0, 40) * KMH, None, accuracy_m=27.0))
        moving += not feed._still.stationary
        if i >= 20:
            assert _metres(v.lat, v.lon) < 15.0
    assert moving / 300 < 0.01


def _pull_away(kmh, accuracy):
    feed, _v, clock = _feed()
    for _ in range(15):
        _push(feed, clock, GpsFix(LAT0, LON0, 0.0, None, accuracy_m=accuracy))
    for n in range(1, 80):
        _push(feed, clock, GpsFix(LAT0 + n * kmh * KMH * M_LAT, LON0, kmh * KMH, 0.0, accuracy_m=accuracy))
        if not feed._still.stationary:
            return n
    return None


def test_pull_away_at_weak_accuracy_is_detected_within_ten_fixes():
    assert _pull_away(30.0, 27.0) <= 10


def test_slow_creep_is_detected_eventually():
    assert _pull_away(8.0, 27.0) <= 40
    assert _pull_away(8.0, 5.0) <= 12
