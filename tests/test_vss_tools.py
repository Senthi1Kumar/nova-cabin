"""Tests for COVESA VSS plugin, interlocks, KUKSA fallback, and engine.vehicle sync."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cabin.guard.classes import tool_class
from cabin.guard.policy import UNKNOWN_SENTINEL
from cabin.tools import Vehicle
from cabin.vehicle_tools import KuksaVssBackend, LocalVssBackend, VssController, install


class _FakeTools:
    def __init__(self) -> None:
        self.schemas = []
        self.methods = {}
        self.captions = {}

    def extend(self, schemas, methods, captions=None):
        self.schemas.extend(schemas)
        self.methods.update(methods)
        if captions:
            self.captions.update(captions)


def test_local_vss_backend_reads_writes_and_forbids_powertrain(tmp_path):
    backend = LocalVssBackend(tmp_path / "vss.db")
    assert backend.get("Vehicle.Powertrain.TractionBattery.StateOfCharge.Current") == 82.0
    assert backend.get("Vehicle.NonExistent.Signal") == UNKNOWN_SENTINEL

    backend.set("Vehicle.Cabin.HVAC.Station.Row1.Driver.Temperature", 23.0)
    assert backend.get("Vehicle.Cabin.HVAC.Station.Row1.Driver.Temperature") == 23.0

    with pytest.raises(PermissionError):
        backend.set("Vehicle.Powertrain.TorqueLimit", 500)
    with pytest.raises(PermissionError):
        backend.set("Vehicle.ADAS.CruiseControl.IsActive", True)
    backend.close()


def test_vss_controller_interlocks_and_sync(tmp_path):
    emitted: list[tuple[str, object]] = []
    veh = Vehicle("Sedan", 37.3, -122.0, "Palo Alto", 80.0, 300.0, 72.0, seat_heat=0, fan=2, ac_on=False)
    engine = SimpleNamespace(
        vehicle=veh,
        cfg=SimpleNamespace(get=lambda _k, d="": d),
        emit=lambda k, v: emitted.append((k, v)),
        tools=_FakeTools(),
        action_handlers={},
        weather=None,
    )
    ctrl = VssController(engine, backend=LocalVssBackend(tmp_path / "vss.db"))

    # Defrost activates AC + minimum fan speed 4; zone split > 3C triggers temp_split flag.
    res = ctrl.set_hvac(driver_temp_c=19.0, passenger_temp_c=24.5, defrost=True, driver_seat_heat=2)
    assert res["temp_split"] is True
    assert res["ac_on"] is True
    assert res["fan_speed"] >= 4
    assert veh.seat_heat == 2
    assert any(k == "vehicle" for k, _ in emitted)
    assert any(k == "vehicle_panel" for k, _ in emitted)

    # Rain interlock blocks opening sunroof unless overridden.
    blocked = ctrl.set_aperture(target="sunroof", position=60, raining=True, override_rain=False)
    assert blocked["blocked"] is True
    assert blocked["position"] == 0

    # High-speed interlock clamps sunroof opening > 20%.
    veh.speed_mps = 32.0  # ~115 km/h
    ctrl.sync_from_vehicle()
    clamped = ctrl.set_aperture(target="sunroof", position=80, raining=False)
    assert clamped["clamped"] is True
    assert clamped["position"] == 20


def test_kuksa_backend_falls_back_cleanly(tmp_path):
    local = LocalVssBackend(tmp_path / "vss.db")
    kuksa = KuksaVssBackend("127.0.0.1:59999", local)
    assert kuksa.get("Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure") == 34.0
    kuksa.set("Vehicle.Body.Lights.Hazard.IsSignaling", True)
    assert kuksa.get("Vehicle.Body.Lights.Hazard.IsSignaling") is True
    with pytest.raises(PermissionError):
        kuksa.set("Vehicle.Chassis.Brake.PedalPosition", 0)
    local.close()


def test_plugin_install_and_guard_tiers(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVA_CABIN_DATA", str(tmp_path))
    emitted: list[tuple[str, object]] = []
    engine = SimpleNamespace(
        vehicle=Vehicle("Sedan", 37.3, -122.0, "Palo Alto", 80.0, 300.0, 72.0),
        cfg=SimpleNamespace(get=lambda _k, d="": d),
        emit=lambda k, v: emitted.append((k, v)),
        tools=_FakeTools(),
        action_handlers={},
        weather=None,
    )
    install(engine)
    assert "vss_get_signals" in engine.tools.methods
    assert "vss_set_hvac" in engine.tools.methods
    assert tool_class("vss_get_signals") == "T0"
    assert tool_class("vss_set_hvac") == "T2"
    assert tool_class("powertrain_override") == "T5"

    asyncio.run(engine.action_handlers["vss_panel_toggle"]({}))
    assert any(k == "vehicle_panel" and v["open"] is True for k, v in emitted)
