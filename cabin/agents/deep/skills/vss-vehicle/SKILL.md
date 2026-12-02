---
name: vss-vehicle
description: Read COVESA VSS vehicle telemetry (battery SOC, tire PSI, DTCs, climate zones, apertures) and adjust cabin HVAC, seat heat, windows, sunroof, or lights within interlock rules.
---

# VSS Vehicle Skill

1. **Read before acting when unsure:** Call `vss_get_signals` or `vss_diagnostics` (`T0`) before changing state or claiming a measurement.
2. **Never fabricate readings:** Any `<UNKNOWN>` field means no live sensor reading is available; state that plainly.
3. **Zone split awareness:** If driver and passenger cabin temperatures differ by more than 3 degrees, warn the driver (`temp_split` obligation).
4. **Weather & speed interlocks:** Never force-open sunroof or windows when rain is forecast or speed exceeds safe thresholds; obey the interlock response returned by `vss_set_aperture`.
5. **Hard safety boundary:** Powertrain, braking, steering, and ADAS actuators are `T5` (strictly forbidden).
