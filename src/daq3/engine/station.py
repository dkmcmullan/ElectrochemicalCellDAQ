"""The bench: owns every instrument. Nothing outside this class talks to hardware."""
from __future__ import annotations

import math

from daq3.core.config import StationConfig
from daq3.core.measurements import PotPoint
from daq3.core.pumps import PumpCommand, PumpCurve, flow_to_mA, mA_to_flow
from daq3.core.thermistor import ThermistorCal, steinhart_hart
from daq3.drivers.interfaces import Potentiostat, Pumps, Scanner


class Station:
    def __init__(self, cfg: StationConfig, pot: Potentiostat, scanner: Scanner, pumps: Pumps,
                 clock, thermistors: dict[str, ThermistorCal], pump_curves: dict[str, PumpCurve],
                 extra_cals: dict[str, ThermistorCal] | None = None):
        self.cfg = cfg
        self.pot, self.scanner, self.pumps = pot, scanner, pumps
        self.clock = clock
        self.thermistors = thermistors
        self.pump_curves = pump_curves
        self.extra_cals = extra_cals or {}
        self.flow = (0.0, 0.0)
        self.pump_mA = (cfg.pumps.stop_mA, cfg.pumps.stop_mA)

    def connect(self) -> dict:
        ids = {}
        for drv in (self.pot, self.scanner, self.pumps):
            ids.update(drv.connect())
        self.pumps.stop()
        return ids

    def scan(self) -> tuple[dict, list[PotPoint]]:
        """One acquisition: potentiostat points first, then the Agilent scan."""
        t0 = self.clock.now()
        points = self.pot.poll()
        raw = self.scanner.read()
        s: dict = {"t_engine": t0}
        for name, cal in self.thermistors.items():
            ohm = raw.get(f"R_{name}", math.nan)
            s[f"R_{name}_ohm"] = ohm
            s[f"T_{name}_C"] = steinhart_hart(cal, ohm)
        s["dT_A_K"] = s["T_sideA_outlet_C"] - s["T_sideA_inlet_C"]
        s["dT_B_K"] = s["T_sideB_outlet_C"] - s["T_sideB_inlet_C"]
        s["V_agilent_V"] = raw.get("V_cell", math.nan)
        if points:
            s["V_vsp_V"], s["I_A"], s["technique"] = points[-1].ewe_V, points[-1].i_A, points[-1].technique
        else:
            s["V_vsp_V"], s["technique"] = math.nan, ""
            s["I_A"] = 0.0 if not self.pot.running() else math.nan
        s["flow_A_ml_min"], s["flow_B_ml_min"] = self.flow
        s["pump_A_mA"], s["pump_B_mA"] = self.pump_mA
        s["scan_s"] = self.clock.now() - t0
        aux = {}
        for x in self.cfg.agilent.extra:            # logged only; never used for safety
            if x.kind == "VDC":
                aux[f"V_{x.name}_V"] = raw.get(f"V_{x.name}", math.nan)
                continue
            ohm = raw.get(f"R_{x.name}", math.nan)
            aux[f"R_{x.name}_ohm"] = ohm
            cal = self.extra_cals.get(x.name)
            if cal is not None:
                aux[f"T_{x.name}_C"] = steinhart_hart(cal, ohm)
        s["aux"] = aux
        return s, points

    def pump_commands(self, a: float, b: float) -> tuple[PumpCommand, PumpCommand]:
        p = self.cfg.pumps
        kw = dict(stop_mA=p.stop_mA, max_mA=p.max_mA, full_scale_ml_min=p.full_scale_ml_min)
        return (flow_to_mA(self.pump_curves["A"], a, **kw), flow_to_mA(self.pump_curves["B"], b, **kw))

    def set_flow(self, a: float, b: float) -> tuple[PumpCommand, PumpCommand]:
        ca, cb = self.pump_commands(a, b)       # raises before touching hardware if impossible
        self.pumps.set_mA(ca.mA, cb.mA)
        self.flow, self.pump_mA = (a, b), (ca.mA, cb.mA)
        return ca, cb

    def set_pump_mA(self, a_mA: float, b_mA: float) -> None:
        """Raw current command, bypassing the flow calibration (used to calibrate the pumps)."""
        p = self.cfg.pumps
        for name, mA in (("A", a_mA), ("B", b_mA)):
            if not (0 <= mA <= 4.0 or 4.0 < mA <= p.max_mA):
                raise ValueError(f"Pump {name}: {mA!r} mA is outside 0-{p.max_mA:g} mA")
        self.pumps.set_mA(a_mA, b_mA)
        self.pump_mA = (a_mA, b_mA)
        self.flow = (mA_to_flow(self.pump_curves["A"], a_mA), mA_to_flow(self.pump_curves["B"], b_mA))

    def all_off(self) -> list[str]:
        """Stop current and pumps. Each attempt is independent; failures are collected."""
        errors = []
        try:
            self.pot.stop()
        except Exception as e:
            errors.append(f"potentiostat stop: {e!r}")
        try:
            self.pumps.stop()
            self.flow, self.pump_mA = (0.0, 0.0), (self.cfg.pumps.stop_mA,) * 2
        except Exception as e:
            errors.append(f"pumps stop: {e!r}")
        return errors

    def close(self) -> list[str]:
        errors = []
        for name, drv in (("potentiostat", self.pot), ("scanner", self.scanner), ("pumps", self.pumps)):
            try:
                drv.close()
            except Exception as e:
                errors.append(f"{name} close: {e!r}")
        return errors
