"""Fake instruments driven by one small physical model of the cell bench.

Good enough to exercise every code path (thermal settling, current steps,
voltage limits, EIS, faults) without hardware. Not a model to fit data with.

    bench = FakeBench(clock, thermistor_cals, pump_curves)
    pot, scanner, pumps = FakePotentiostat(bench), FakeScanner(bench), FakePumps(bench)

Tests can inject faults through bench.faults, e.g. bench.faults["open:ambient"] = True.
"""
from __future__ import annotations

import cmath
import math
import random

from daq3.core.clock import FakeClock
from daq3.core.eis import sweep_duration_s
from daq3.core.measurements import EisPoint, PotPoint
from daq3.core.pumps import PumpCurve, mA_to_flow
from daq3.core.thermistor import ThermistorCal, resistance_for_temperature

T_K = 295.0
CP_J_PER_ML_K = 4.0          # rough volumetric heat capacity of the electrolytes
HEAT_RECOVERY = 0.5          # fraction of cell heat seen at the outlet thermistor


class FakeBench:
    # electrical model (64 cm2 cell, about 2.8 ohm cm2 ohmic)
    R_OHM = 2.8 / 64
    R_CT = 0.02
    R_MT_AT_1_ML_MIN = 0.4        # mass-transport resistance scales as 1/flow
    C_DL = 0.5                    # F
    L_LEADS = 50e-9               # H
    TAU_DIFF = 2.0                # s
    TAU_POL = 10.0                # s, polarization rise/decay
    OCV0 = -0.054                 # V
    OCV_PER_C = 1e-5              # V/C, crude SOC dependence
    ALPHA_A = 1.4e-3              # V/K, ferricyanide side
    ALPHA_B = 0.7e-3              # V/K, iodide side
    TAU_DT = 90.0                 # s, outlet-minus-inlet response
    TAU_TANK = 900.0              # s

    def __init__(self, clock: FakeClock, thermistors: dict[str, ThermistorCal],
                 pump_curves: dict[str, PumpCurve], seed: int = 1):
        self.clock = clock
        self.cals = thermistors
        self.curves = pump_curves
        self.rng = random.Random(seed)
        self.faults: dict[str, bool] = {}
        self.t = clock.now()
        self.flow = [0.0, 0.0]
        self.charge = 0.0
        self.eta = 0.0
        self.dT = [0.0, 0.0]
        self.tank = [0.15, -0.10]          # tank offsets from ambient, K
        self.technique = None              # set by FakePotentiostat
        self.i_read_offset_A = 0.0         # potentiostat current READING minus the real current

    # ---- model
    def ambient(self, t: float) -> float:
        return 22.0 + 0.02 * math.sin(2 * math.pi * t / 3600)

    def current_at(self, t: float) -> float:
        tech = self.technique
        if tech and tech["kind"] == "CP" and tech["t0"] <= t < tech["end"]:
            return tech["current"]
        return 0.0

    def r_mt(self) -> float:
        f = max(min(self.flow), 0.5)
        return self.R_MT_AT_1_ML_MIN / f

    def ocv(self) -> float:
        return self.OCV0 + self.OCV_PER_C * self.charge

    def voltage(self) -> float:
        return self.ocv() + self.current_at(self.t) * self.R_OHM + self.eta

    def advance_to(self, t_target: float) -> None:
        """Step the model forward (1 s substeps, split exactly at technique ends)."""
        while self.t < t_target - 1e-12:
            t_next = min(t_target, self.t + 1.0)
            tech = self.technique
            if tech and self.t < tech["end"] < t_next:
                t_next = tech["end"]
            dt = t_next - self.t
            mid = self.t + dt / 2
            i = self.current_at(mid)
            self.charge += i * dt
            r_pol = self.R_CT + self.r_mt()
            self.eta = i * r_pol + (self.eta - i * r_pol) * math.exp(-dt / self.TAU_POL)
            for k, (alpha, sign) in enumerate(((self.ALPHA_A, -1), (self.ALPHA_B, +1))):
                flow = self.flow[k]
                if flow > 0:
                    heat = sign * i * T_K * alpha + i * i * self.R_OHM / 2
                    target = HEAT_RECOVERY * heat / (flow / 60 * CP_J_PER_ML_K)
                else:
                    target = 0.0
                self.dT[k] = target + (self.dT[k] - target) * math.exp(-dt / self.TAU_DT)
                tank_target = 0.3 * target + (0.15 if k == 0 else -0.10)
                self.tank[k] = tank_target + (self.tank[k] - tank_target) * math.exp(-dt / self.TAU_TANK)
            self.t = t_next

    def temperatures(self) -> dict[str, float]:
        amb = self.ambient(self.t)
        pump_heat = [0.02 if f > 0 else 0.0 for f in self.flow]
        a_in = amb + self.tank[0] + pump_heat[0]
        b_in = amb + self.tank[1] + pump_heat[1]
        return {"sideA_inlet": a_in, "sideA_outlet": a_in + self.dT[0],
                "sideB_inlet": b_in, "sideB_outlet": b_in + self.dT[1],
                "ambient": amb, "sideA_tank": amb + self.tank[0], "sideB_tank": amb + self.tank[1]}

    def impedance(self, f: float) -> complex:
        w = 2 * math.pi * f
        z_ct = 1 / (1 / self.R_CT + 1j * w * self.C_DL)
        s = cmath.sqrt(1j * w * self.TAU_DIFF)
        z_mt = self.r_mt() * cmath.tanh(s) / s
        return self.R_OHM + 1j * w * self.L_LEADS + z_ct + z_mt


class FakePotentiostat:
    RECORD_DT = 1.0      # s between recorded points

    def __init__(self, bench: FakeBench):
        self.b = bench
        self._id = 0
        self._next_k = 0
        self._spectrum: list[EisPoint] = []

    def connect(self) -> dict:
        return {"potentiostat": "FAKE VSP-300 (simulation)"}

    def _start(self, kind: str, duration: float, **extra) -> None:
        self.stop()
        self.b.advance_to(self.b.clock.now())
        self._id += 1
        self._next_k = 0
        now = self.b.clock.now()
        self.b.technique = dict(kind=kind, id=self._id, t0=now, end=now + duration,
                                reason="duration", polled_to=now, **extra)

    def start_ocv(self, max_s: float) -> None:
        self._start("OCV", max_s)

    def start_cp(self, current_A, duration_s, v_min, v_max) -> None:
        self._start("CP", duration_s, current=current_A, v_min=v_min, v_max=v_max)

    def start_peis(self, freqs_Hz, amplitude_V) -> None:
        f_hi, f_lo = max(freqs_Hz), min(freqs_Hz)
        ppd = max(1, round((len(freqs_Hz) - 1) / math.log10(f_hi / f_lo)))
        self._start("PEIS", sweep_duration_s(f_hi, f_lo, ppd), freqs=list(freqs_Hz))
        noise = 1 + 0.001 * self.b.rng.gauss(0, 1)
        self._spectrum = [EisPoint(f, z.real * noise, z.imag * noise)
                          for f in freqs_Hz for z in [self.b.impedance(f)]]

    def stop(self) -> None:
        tech = self.b.technique
        now = self.b.clock.now()
        if tech and now < tech["end"]:
            self.b.advance_to(now)
            tech["end"] = now
            tech["reason"] = "stopped"

    def running(self) -> bool:
        tech = self.b.technique
        return bool(tech) and self.b.clock.now() < tech["end"]

    def stop_reason(self) -> str:
        tech = self.b.technique
        return "" if not tech or self.running() else tech["reason"]

    def poll(self) -> list[PotPoint]:
        tech = self.b.technique
        if not tech:
            return []
        now = self.b.clock.now()
        out = []
        while not tech.get("final_sent"):
            t = tech["t0"] + self._next_k * self.RECORD_DT
            last = t >= tech["end"]
            if last:
                t = tech["end"]                  # final point exactly at the technique end
            if t > now:
                break
            self.b.advance_to(t)
            i = tech["current"] if tech["kind"] == "CP" else 0.0   # held through the end instant
            v = self.b.ocv() + i * self.b.R_OHM + self.b.eta + 0.5e-3 + self.b.rng.gauss(0, 20e-6)
            i_read = i + self.b.i_read_offset_A if tech["kind"] == "CP" else 0.0
            out.append(PotPoint(t, v, i_read, tech["id"], tech["kind"]))
            if tech["kind"] == "CP" and not last and not tech["v_min"] <= v <= tech["v_max"]:
                tech["end"], tech["reason"] = t, "voltage_limit"
                tech["final_sent"] = True
                break
            if last:
                tech["final_sent"] = True
                break
            self._next_k += 1
        return out

    def spectrum(self) -> list[EisPoint]:
        return list(self._spectrum)

    def close(self) -> None:
        self.stop()


class FakeScanner:
    SCAN_TIME_S = 0.8     # the real 34972A takes about this long for 8 channels

    def __init__(self, bench: FakeBench, extras=()):
        self.b = bench
        self.extras = tuple(extras)

    def connect(self) -> dict:
        return {"scanner": "FAKE Agilent 34972A (simulation)"}

    def read(self) -> dict[str, float]:
        self.b.clock.advance(self.SCAN_TIME_S)
        self.b.advance_to(self.b.clock.now())
        temps = self.b.temperatures()
        out = {}
        for name, cal in self.b.cals.items():
            if self.b.faults.get(f"open:{name}"):
                out[f"R_{name}"] = 9.9e37        # Agilent overload value
                continue
            t = temps[name] + self.b.rng.gauss(0, 0.002)
            if self.b.faults.get(f"hot:{name}"):
                t += 60.0
            out[f"R_{name}"] = resistance_for_temperature(cal, t)
        out["V_cell"] = self.b.voltage() + self.b.rng.gauss(0, 20e-6)
        cal = next(iter(self.b.cals.values()))
        for k, x in enumerate(self.extras):           # extras: water-jacket-like temperatures
            if x.kind == "VDC":
                out[f"V_{x.name}"] = self.b.rng.gauss(0, 1e-5)
            else:
                t = temps["sideA_tank" if k % 2 == 0 else "sideB_tank"] - 0.3 + 0.1 * (k // 2)
                out[f"R_{x.name}"] = resistance_for_temperature(cal, t + self.b.rng.gauss(0, 0.002))
        return out

    def close(self) -> None:
        pass


class FakePumps:
    def __init__(self, bench: FakeBench, stop_mA: float = 0.0):
        self.b = bench
        self.stop_mA = stop_mA
        self.mA = (stop_mA, stop_mA)

    def connect(self) -> dict:
        return {"pumps": "FAKE cDAQ current output (simulation)"}

    def set_mA(self, a_mA: float, b_mA: float) -> None:
        self.b.advance_to(self.b.clock.now())
        self.mA = (a_mA, b_mA)
        self.b.flow = [mA_to_flow(self.b.curves["A"], a_mA), mA_to_flow(self.b.curves["B"], b_mA)]

    def stop(self) -> None:
        self.set_mA(self.stop_mA, self.stop_mA)

    def close(self) -> None:
        pass
