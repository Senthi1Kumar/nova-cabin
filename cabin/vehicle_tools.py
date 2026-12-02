"""COVESA VSS vehicle signals, deterministic interlocks, optional KUKSA adapter, and plugin wiring."""
from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any, Protocol

from .guard.policy import UNKNOWN_SENTINEL
from .wallet import data_dir

log = logging.getLogger("vehicle.vss")

DEFAULT_VSS_SIGNALS: dict[str, Any] = {
    "Vehicle.Cabin.HVAC.Station.Row1.Driver.Temperature": 22.0,
    "Vehicle.Cabin.HVAC.Station.Row1.Passenger.Temperature": 22.0,
    "Vehicle.Cabin.HVAC.Station.Row2.Driver.Temperature": 21.5,
    "Vehicle.Cabin.HVAC.IsAirConditioningActive": True,
    "Vehicle.Cabin.HVAC.Station.Row1.Driver.FanSpeed": 3,
    "Vehicle.Cabin.HVAC.IsFrontDefrosterActive": False,
    "Vehicle.Cabin.Seat.Row1.DriverSide.Heating": 0,
    "Vehicle.Cabin.Seat.Row1.PassengerSide.Heating": 0,
    "Vehicle.Cabin.Sunroof.Position": 0,
    "Vehicle.Cabin.Door.Row1.DriverSide.Window.Position": 0,
    "Vehicle.Cabin.Door.Row1.PassengerSide.Window.Position": 0,
    "Vehicle.Body.Lights.Beam.Low.IsOn": True,
    "Vehicle.Body.Lights.Hazard.IsSignaling": False,
    "Vehicle.Cabin.Infotainment.Media.PlaybackState": "stopped",
    "Vehicle.Cabin.Infotainment.Media.Volume": 40,
    "Vehicle.Powertrain.TractionBattery.StateOfCharge.Current": 82.0,
    "Vehicle.Powertrain.TractionBattery.Range": 409.0,
    "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure": 34.0,
    "Vehicle.Chassis.Axle.Row1.Wheel.Right.Tire.Pressure": 34.0,
    "Vehicle.Chassis.Axle.Row2.Wheel.Left.Tire.Pressure": 33.0,
    "Vehicle.Chassis.Axle.Row2.Wheel.Right.Tire.Pressure": 34.0,
    "Vehicle.OBD.DTCList": [],
    "Vehicle.Speed": 0.0,
}

FORBIDDEN_WRITE_PREFIXES = (
    "Vehicle.Powertrain.",
    "Vehicle.Chassis.Brake.",
    "Vehicle.Chassis.SteeringWheel.",
    "Vehicle.ADAS.",
)


class VssBackend(Protocol):
    def get(self, path: str) -> Any: ...
    def set(self, path: str, value: Any) -> None: ...
    def list_signals(self, prefix: str = "") -> dict[str, Any]: ...


class LocalVssBackend:
    """SQLite-backed COVESA VSS v4 signal tree."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or (data_dir() / "vss_signals.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS signals (path TEXT PRIMARY KEY, value_json TEXT NOT NULL)"
        )
        for k, v in DEFAULT_VSS_SIGNALS.items():
            self._db.execute(
                "INSERT OR IGNORE INTO signals(path, value_json) VALUES (?, ?)",
                (k, json.dumps(v)),
            )
        self._db.commit()

    def get(self, path: str) -> Any:
        row = self._db.execute("SELECT value_json FROM signals WHERE path = ?", (path,)).fetchone()
        return json.loads(row[0]) if row else UNKNOWN_SENTINEL

    def set(self, path: str, value: Any) -> None:
        if any(path.startswith(p) for p in FORBIDDEN_WRITE_PREFIXES):
            raise PermissionError(f"T5 forbidden VSS actuator path: {path}")
        self._db.execute(
            "INSERT INTO signals(path, value_json) VALUES (?, ?) "
            "ON CONFLICT(path) DO UPDATE SET value_json = excluded.value_json",
            (path, json.dumps(value)),
        )
        self._db.commit()

    def list_signals(self, prefix: str = "") -> dict[str, Any]:
        if prefix:
            rows = self._db.execute("SELECT path, value_json FROM signals WHERE path LIKE ?", (f"{prefix}%",)).fetchall()
        else:
            rows = self._db.execute("SELECT path, value_json FROM signals").fetchall()
        return {p: json.loads(v) for p, v in rows}

    def close(self) -> None:
        self._db.close()


class KuksaVssBackend:
    """Optional Eclipse KUKSA Databroker adapter with clean fallback to LocalVssBackend."""

    def __init__(self, endpoint: str, fallback: LocalVssBackend) -> None:
        self.endpoint = endpoint
        self.fallback = fallback
        self._host, _, raw_port = endpoint.partition(":")
        self._port = int(raw_port) if raw_port.isdigit() else 55555

    def _client(self):
        from kuksa_client.grpc import VSSClient  # type: ignore[import-not-found]
        return VSSClient(self._host, self._port)

    def get(self, path: str) -> Any:
        try:
            with self._client() as cli:
                vals = cli.get_current_values([path])
                dp = vals.get(path)
                if dp is not None and dp.value is not None:
                    self.fallback.set(path, dp.value) if not any(
                        path.startswith(p) for p in FORBIDDEN_WRITE_PREFIXES
                    ) else None
                    return dp.value
        except Exception as e:  # noqa: BLE001
            log.debug("kuksa get fallback for %s (%s)", path, type(e).__name__)
        return self.fallback.get(path)

    def set(self, path: str, value: Any) -> None:
        if any(path.startswith(p) for p in FORBIDDEN_WRITE_PREFIXES):
            raise PermissionError(f"T5 forbidden VSS actuator path: {path}")
        self.fallback.set(path, value)
        try:
            from kuksa_client.grpc import Datapoint  # type: ignore[import-not-found]
            with self._client() as cli:
                cli.set_target_values({path: Datapoint(value)})
        except Exception as e:  # noqa: BLE001
            log.debug("kuksa set fallback for %s (%s)", path, type(e).__name__)

    def list_signals(self, prefix: str = "") -> dict[str, Any]:
        return self.fallback.list_signals(prefix)


class VssController:
    """Deterministic COVESA VSS state manager + cabin safety interlocks."""

    def __init__(self, engine, backend: VssBackend | None = None) -> None:
        self.engine = engine
        if backend is not None:
            self.backend = backend
        else:
            local = LocalVssBackend()
            cfg = getattr(engine, "cfg", None)
            url = (cfg.get("KUKSA_DATABROKER_URL", "") if cfg is not None else "").strip()
            self.backend = KuksaVssBackend(url, local) if url else local
        self.sync_from_vehicle()

    def sync_from_vehicle(self) -> None:
        v = getattr(self.engine, "vehicle", None)
        if v is None:
            return
        self.backend.set("Vehicle.Cabin.HVAC.Station.Row1.Driver.Temperature", round((v.cabin_temp_f - 32.0) * 5.0 / 9.0, 1))
        self.backend.set("Vehicle.Cabin.Seat.Row1.DriverSide.Heating", int(v.seat_heat))
        self.backend.set("Vehicle.Cabin.HVAC.Station.Row1.Driver.FanSpeed", int(v.fan))
        self.backend.set("Vehicle.Cabin.HVAC.IsAirConditioningActive", bool(v.ac_on))
        # Powertrain / Chassis values updated directly on underlying local SQLite table
        local = self.backend.fallback if isinstance(self.backend, KuksaVssBackend) else self.backend
        if isinstance(local, LocalVssBackend):
            local._db.execute(
                "INSERT OR REPLACE INTO signals(path, value_json) VALUES (?, ?)",
                ("Vehicle.Powertrain.TractionBattery.StateOfCharge.Current", json.dumps(round(v.battery_pct, 1))),
            )
            local._db.execute(
                "INSERT OR REPLACE INTO signals(path, value_json) VALUES (?, ?)",
                ("Vehicle.Powertrain.TractionBattery.Range", json.dumps(round(v.range_mi * 1.60934, 1))),
            )
            local._db.execute(
                "INSERT OR REPLACE INTO signals(path, value_json) VALUES (?, ?)",
                ("Vehicle.Speed", json.dumps(round(v.speed_mps * 3.6, 1))),
            )
            local._db.commit()

    def _sync_to_vehicle(self) -> None:
        v = getattr(self.engine, "vehicle", None)
        if v is None:
            return
        drv_c = float(self.backend.get("Vehicle.Cabin.HVAC.Station.Row1.Driver.Temperature"))
        v.cabin_temp_f = round(drv_c * 9.0 / 5.0 + 32.0, 1)
        v.seat_heat = int(self.backend.get("Vehicle.Cabin.Seat.Row1.DriverSide.Heating"))
        v.fan = int(self.backend.get("Vehicle.Cabin.HVAC.Station.Row1.Driver.FanSpeed"))
        v.ac_on = bool(self.backend.get("Vehicle.Cabin.HVAC.IsAirConditioningActive"))
        if hasattr(self.engine, "emit"):
            self.engine.emit("vehicle", v.snapshot())
            self.engine.emit("vehicle_panel", self.panel_snapshot(open=True))

    def get_signals(self, signals: list[str] | None = None, prefix: str = "") -> dict[str, Any]:
        self.sync_from_vehicle()
        if signals:
            return {s: self.backend.get(s) for s in signals}
        return self.backend.list_signals(prefix)

    def diagnostics(self) -> dict[str, Any]:
        self.sync_from_vehicle()
        return {
            "battery_pct": self.backend.get("Vehicle.Powertrain.TractionBattery.StateOfCharge.Current"),
            "range_km": self.backend.get("Vehicle.Powertrain.TractionBattery.Range"),
            "speed_kmh": self.backend.get("Vehicle.Speed"),
            "tires_psi": {
                "fl": self.backend.get("Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure"),
                "fr": self.backend.get("Vehicle.Chassis.Axle.Row1.Wheel.Right.Tire.Pressure"),
                "rl": self.backend.get("Vehicle.Chassis.Axle.Row2.Wheel.Left.Tire.Pressure"),
                "rr": self.backend.get("Vehicle.Chassis.Axle.Row2.Wheel.Right.Tire.Pressure"),
            },
            "dtcs": self.backend.get("Vehicle.OBD.DTCList"),
            "sunroof_pct": self.backend.get("Vehicle.Cabin.Sunroof.Position"),
            "low_beam_on": self.backend.get("Vehicle.Body.Lights.Beam.Low.IsOn"),
        }

    def set_hvac(
        self,
        *,
        driver_temp_c: float | None = None,
        passenger_temp_c: float | None = None,
        fan_speed: int | None = None,
        ac_on: bool | None = None,
        defrost: bool | None = None,
        driver_seat_heat: int | None = None,
        passenger_seat_heat: int | None = None,
    ) -> dict[str, Any]:
        if driver_temp_c is not None:
            self.backend.set("Vehicle.Cabin.HVAC.Station.Row1.Driver.Temperature", max(15.0, min(30.0, float(driver_temp_c))))
        if passenger_temp_c is not None:
            self.backend.set("Vehicle.Cabin.HVAC.Station.Row1.Passenger.Temperature", max(15.0, min(30.0, float(passenger_temp_c))))
        if fan_speed is not None:
            self.backend.set("Vehicle.Cabin.HVAC.Station.Row1.Driver.FanSpeed", max(0, min(7, int(fan_speed))))
        if ac_on is not None:
            self.backend.set("Vehicle.Cabin.HVAC.IsAirConditioningActive", bool(ac_on))
        if driver_seat_heat is not None:
            self.backend.set("Vehicle.Cabin.Seat.Row1.DriverSide.Heating", max(0, min(3, int(driver_seat_heat))))
        if passenger_seat_heat is not None:
            self.backend.set("Vehicle.Cabin.Seat.Row1.PassengerSide.Heating", max(0, min(3, int(passenger_seat_heat))))
        if defrost is not None:
            self.backend.set("Vehicle.Cabin.HVAC.IsFrontDefrosterActive", bool(defrost))
            if defrost:
                # Defrost interlock: ensure compressor active and minimum demist fan speed.
                self.backend.set("Vehicle.Cabin.HVAC.IsAirConditioningActive", True)
                cur_fan = int(self.backend.get("Vehicle.Cabin.HVAC.Station.Row1.Driver.FanSpeed"))
                if cur_fan < 4:
                    self.backend.set("Vehicle.Cabin.HVAC.Station.Row1.Driver.FanSpeed", 4)

        drv = float(self.backend.get("Vehicle.Cabin.HVAC.Station.Row1.Driver.Temperature"))
        pax = float(self.backend.get("Vehicle.Cabin.HVAC.Station.Row1.Passenger.Temperature"))
        temp_split = abs(drv - pax) > 3.0
        self._sync_to_vehicle()
        return {
            "driver_temp_c": drv,
            "passenger_temp_c": pax,
            "fan_speed": self.backend.get("Vehicle.Cabin.HVAC.Station.Row1.Driver.FanSpeed"),
            "ac_on": self.backend.get("Vehicle.Cabin.HVAC.IsAirConditioningActive"),
            "defrost": self.backend.get("Vehicle.Cabin.HVAC.IsFrontDefrosterActive"),
            "driver_seat_heat": self.backend.get("Vehicle.Cabin.Seat.Row1.DriverSide.Heating"),
            "temp_split": temp_split,
        }

    def set_aperture(
        self,
        *,
        target: str,
        position: int,
        raining: bool = False,
        override_rain: bool = False,
    ) -> dict[str, Any]:
        pos = max(0, min(100, int(position)))
        key_map = {
            "sunroof": "Vehicle.Cabin.Sunroof.Position",
            "driver_window": "Vehicle.Cabin.Door.Row1.DriverSide.Window.Position",
            "passenger_window": "Vehicle.Cabin.Door.Row1.PassengerSide.Window.Position",
        }
        vss_path = key_map.get(target)
        if not vss_path:
            return {"error": f"unknown aperture target {target!r}"}

        speed_kmh = float(self.backend.get("Vehicle.Speed") or 0.0)
        if pos > 0 and raining and not override_rain:
            return {
                "blocked": True,
                "reason": "Rain detected; keep aperture closed unless override_rain=True.",
                "target": target,
                "position": self.backend.get(vss_path),
            }
        if target == "sunroof" and pos > 20 and speed_kmh > 100.0:
            pos = 20
            self.backend.set(vss_path, pos)
            self._sync_to_vehicle()
            return {"target": target, "position": pos, "clamped": True, "reason": "Speed > 100 km/h limits sunroof to vent (20%)."}

        self.backend.set(vss_path, pos)
        self._sync_to_vehicle()
        return {"target": target, "position": pos, "clamped": False}

    def set_lights(self, *, low_beam: bool | None = None, hazard: bool | None = None) -> dict[str, Any]:
        if low_beam is not None:
            self.backend.set("Vehicle.Body.Lights.Beam.Low.IsOn", bool(low_beam))
        if hazard is not None:
            self.backend.set("Vehicle.Body.Lights.Hazard.IsSignaling", bool(hazard))
        self._sync_to_vehicle()
        return {
            "low_beam": self.backend.get("Vehicle.Body.Lights.Beam.Low.IsOn"),
            "hazard": self.backend.get("Vehicle.Body.Lights.Hazard.IsSignaling"),
        }

    def set_media(self, *, playback: str | None = None, volume: int | None = None) -> dict[str, Any]:
        if playback is not None:
            self.backend.set("Vehicle.Cabin.Infotainment.Media.PlaybackState", str(playback))
        if volume is not None:
            self.backend.set("Vehicle.Cabin.Infotainment.Media.Volume", max(0, min(100, int(volume))))
        return {
            "playback": self.backend.get("Vehicle.Cabin.Infotainment.Media.PlaybackState"),
            "volume": self.backend.get("Vehicle.Cabin.Infotainment.Media.Volume"),
        }

    def panel_snapshot(self, *, open: bool = False) -> dict[str, Any]:
        self.sync_from_vehicle()
        drv_c = float(self.backend.get("Vehicle.Cabin.HVAC.Station.Row1.Driver.Temperature"))
        pax_c = float(self.backend.get("Vehicle.Cabin.HVAC.Station.Row1.Passenger.Temperature"))
        return {
            "open": open,
            "driverTempC": drv_c,
            "passengerTempC": pax_c,
            "tempSplit": abs(drv_c - pax_c) > 3.0,
            "fanSpeed": self.backend.get("Vehicle.Cabin.HVAC.Station.Row1.Driver.FanSpeed"),
            "acOn": self.backend.get("Vehicle.Cabin.HVAC.IsAirConditioningActive"),
            "defrost": self.backend.get("Vehicle.Cabin.HVAC.IsFrontDefrosterActive"),
            "driverSeatHeat": self.backend.get("Vehicle.Cabin.Seat.Row1.DriverSide.Heating"),
            "sunroofPct": self.backend.get("Vehicle.Cabin.Sunroof.Position"),
            "driverWindowPct": self.backend.get("Vehicle.Cabin.Door.Row1.DriverSide.Window.Position"),
            "lowBeam": self.backend.get("Vehicle.Body.Lights.Beam.Low.IsOn"),
            "hazard": self.backend.get("Vehicle.Body.Lights.Hazard.IsSignaling"),
            "batteryPct": self.backend.get("Vehicle.Powertrain.TractionBattery.StateOfCharge.Current"),
            "rangeKm": self.backend.get("Vehicle.Powertrain.TractionBattery.Range"),
            "speedKmh": self.backend.get("Vehicle.Speed"),
            "tirePsi": {
                "fl": self.backend.get("Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure"),
                "fr": self.backend.get("Vehicle.Chassis.Axle.Row1.Wheel.Right.Tire.Pressure"),
                "rl": self.backend.get("Vehicle.Chassis.Axle.Row2.Wheel.Left.Tire.Pressure"),
                "rr": self.backend.get("Vehicle.Chassis.Axle.Row2.Wheel.Right.Tire.Pressure"),
            },
            "dtcs": self.backend.get("Vehicle.OBD.DTCList"),
        }


SCHEMAS = [
    {"type": "function", "function": {
        "name": "vss_get_signals",
        "description": "Read COVESA VSS vehicle signals by signal name list or prefix.",
        "parameters": {"type": "object", "properties": {
            "signals": {"type": "array", "items": {"type": "string"}},
            "prefix": {"type": "string"}}}}},
    {"type": "function", "function": {
        "name": "vss_diagnostics",
        "description": "Read battery SOC, EV range, speed, tire pressures, DTC list, and body summary.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "vss_set_hvac",
        "description": "Adjust zone HVAC temperatures (C), fan speed (0-7), AC, defrost, or seat heating (0-3).",
        "parameters": {"type": "object", "properties": {
            "driver_temp_c": {"type": "number"}, "passenger_temp_c": {"type": "number"},
            "fan_speed": {"type": "integer"}, "ac_on": {"type": "boolean"},
            "defrost": {"type": "boolean"}, "driver_seat_heat": {"type": "integer"},
            "passenger_seat_heat": {"type": "integer"}}}}},
    {"type": "function", "function": {
        "name": "vss_set_aperture",
        "description": "Open/close sunroof, driver_window, or passenger_window (position 0-100) with rain/speed interlocks.",
        "parameters": {"type": "object", "properties": {
            "target": {"type": "string", "enum": ["sunroof", "driver_window", "passenger_window"]},
            "position": {"type": "integer"}, "override_rain": {"type": "boolean"}},
            "required": ["target", "position"]}}},
    {"type": "function", "function": {
        "name": "vss_set_lights",
        "description": "Toggle low beam headlights or hazard lights.",
        "parameters": {"type": "object", "properties": {
            "low_beam": {"type": "boolean"}, "hazard": {"type": "boolean"}}}}},
    {"type": "function", "function": {
        "name": "vss_set_media",
        "description": "Set cabin infotainment playback state or volume (0-100).",
        "parameters": {"type": "object", "properties": {
            "playback": {"type": "string"}, "volume": {"type": "integer"}}}}},
]


def install(engine) -> None:
    vss = VssController(engine)
    engine.vss = vss
    panel_state = {"open": False}

    async def _rain_now() -> bool:
        wx = getattr(engine, "weather", None)
        v = getattr(engine, "vehicle", None)
        if wx is None or v is None:
            return False
        try:
            fc = await wx.forecast(v.lat, v.lon, 1)
            today = (fc.get("days") or [{}])[0]
            return float(today.get("rain_in_h") or 0.0) > 0.0
        except Exception:  # noqa: BLE001
            return False

    async def vss_get_signals(signals: list[str] | None = None, prefix: str = ""):
        return vss.get_signals(signals=signals, prefix=prefix), None, None

    async def vss_diagnostics():
        return vss.diagnostics(), None, None

    async def vss_set_hvac(**kwargs):
        res = vss.set_hvac(**kwargs)
        return res, None, None

    async def vss_set_aperture(target: str, position: int, override_rain: bool = False):
        raining = await _rain_now()
        res = vss.set_aperture(target=target, position=position, raining=raining, override_rain=override_rain)
        return res, None, None

    async def vss_set_lights(**kwargs):
        return vss.set_lights(**kwargs), None, None

    async def vss_set_media(**kwargs):
        return vss.set_media(**kwargs), None, None

    async def toggle_panel(payload: dict) -> None:
        want = payload.get("open") if isinstance(payload, dict) and "open" in payload else (not panel_state["open"])
        panel_state["open"] = bool(want)
        engine.emit("vehicle_panel", vss.panel_snapshot(open=panel_state["open"]))

    async def vss_action(payload: dict) -> None:
        if not isinstance(payload, dict):
            return
        act = str(payload.get("action") or "")
        if act == "defrost":
            vss.set_hvac(defrost=bool(payload.get("value", True)))
        elif act == "sunroof":
            await vss_set_aperture(target="sunroof", position=int(payload.get("position", 0)))
        elif act == "hazard":
            vss.set_lights(hazard=bool(payload.get("value", False)))
        elif act == "low_beam":
            vss.set_lights(low_beam=bool(payload.get("value", True)))
        engine.emit("vehicle_panel", vss.panel_snapshot(open=panel_state["open"]))

    engine.tools.extend(
        SCHEMAS,
        {
            "vss_get_signals": vss_get_signals,
            "vss_diagnostics": vss_diagnostics,
            "vss_set_hvac": vss_set_hvac,
            "vss_set_aperture": vss_set_aperture,
            "vss_set_lights": vss_set_lights,
            "vss_set_media": vss_set_media,
        },
        {
            "vss_get_signals": "Reading vehicle signals",
            "vss_diagnostics": "Running vehicle diagnostics",
            "vss_set_hvac": "Adjusting cabin HVAC",
            "vss_set_aperture": "Adjusting aperture",
            "vss_set_lights": "Adjusting vehicle lights",
            "vss_set_media": "Adjusting media",
        },
    )
    handlers = getattr(engine, "action_handlers", None)
    if handlers is not None:
        handlers["vss_panel_toggle"] = toggle_panel
        handlers["vss_action"] = vss_action
