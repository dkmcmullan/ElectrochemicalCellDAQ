"""The building blocks of every experiment.

Each step has:
  rule()        one line for the Sequence tab: how the step ends
  params()      its settings, saved with the run
  estimate(p)   advances the plan (time range, charge/SOC, problems) before Start
  run(ctx)      does the work, calling ctx.tick() for every scan; returns a result dict

Steps never talk to instruments except through ctx.station, and never write
files except through ctx.store / ctx.event.
"""
from __future__ import annotations

import math
import statistics
from typing import TYPE_CHECKING

from daq3.core.config import EisSettings, EquilibrateTiming, THERMISTOR_NAMES
from daq3.core.eis import frequencies, hfr_from_spectrum, low_freq_resistance, sweep_duration_s
from daq3.core.stats import stable, trend
from daq3.engine.context import Fault, RunContext

if TYPE_CHECKING:
    from daq3.engine.planning import Plan

OCV_MARGIN_S = 120.0     # extra length on zero-current techniques so they outlast their step


def _mins(seconds: float) -> str:
    return f"{seconds / 60:.0f} min" if seconds >= 120 else f"{seconds:.0f} s"


class Step:
    kind = "step"

    def __init__(self, label: str):
        self.label = label

    def params(self) -> dict:
        return {}

    def rule(self) -> str:
        return ""

    def estimate(self, p: "Plan") -> None:
        pass

    def run(self, ctx: RunContext) -> dict:
        raise NotImplementedError


# --------------------------------------------------------------------------- preflight

class Preflight(Step):
    """v2's passive checks: every sensor reads sensibly before anything moves."""
    kind = "preflight"

    def __init__(self, samples: int, spread_warn_K: float = 2.0):
        super().__init__("Preflight checks")
        self.samples, self.spread_warn_K = samples, spread_warn_K

    def params(self):
        return {"samples": self.samples, "spread_warn_K": self.spread_warn_K}

    def rule(self):
        return f"{self.samples} scans; stops the run if any sensor is invalid"

    def estimate(self, p):
        p.add_time(self.samples * p.cfg.sample_interval_s)

    def run(self, ctx):
        cfg = ctx.cfg
        ctx.station.pot.start_ocv(self.samples * cfg.sample_interval_s + OCV_MARGIN_S)
        rows = [ctx.tick(f"preflight scan {k + 1}/{self.samples}", strict=False) for k in range(self.samples)]
        ctx.station.pot.stop()
        problems, report = [], {}
        lim = cfg.limits
        for name, cal in ctx.station.thermistors.items():
            vals = [r[f"T_{name}_C"] for r in rows]
            if not all(math.isfinite(v) for v in vals):
                problems.append(f"{name} (CH{cal.channel}) reading invalid")
                continue
            mean, sd = statistics.mean(vals), statistics.pstdev(vals)
            report[name] = {"channel": cal.channel, "mean_C": mean, "sd_K": sd,
                            "calibration_rms_C": cal.rms_error_C}
            if not lim.temperature_min_C <= mean <= lim.temperature_max_C:
                problems.append(f"{name} {mean:.2f} °C outside temperature limits")
            if not cal.reference_min_C <= mean <= cal.reference_max_C:
                ctx.warn(f"{name} {mean:.2f} °C is outside its calibration range "
                         f"({cal.reference_min_C:g}–{cal.reference_max_C:g} °C)", key=f"cal_range:{name}")
            if sd > cfg.stability.noise_K:
                ctx.warn(f"{name} noise {sd * 1000:.1f} mK exceeds {cfg.stability.noise_K * 1000:g} mK",
                         key=f"noise:{name}")
        temps = [v["mean_C"] for v in report.values()]
        if len(temps) == len(THERMISTOR_NAMES) and max(temps) - min(temps) > self.spread_warn_K:
            ctx.warn(f"Thermistors span {max(temps) - min(temps):.2f} K at start "
                     "(could be real gradients; nothing is auto-zeroed)", key="spread")
        volts = [r["V_agilent_V"] for r in rows]
        ocv = statistics.mean(volts) if all(math.isfinite(v) for v in volts) else math.nan
        if not (math.isfinite(ocv) and lim.cell_voltage_min_V < ocv < lim.cell_voltage_max_V):
            problems.append(f"cell OCV {ocv:+.4f} V invalid or outside voltage limits")
        for pump, curve in ctx.station.pump_curves.items():
            if curve.status == "provisional":
                ctx.warn(f"Pump {pump} calibration is provisional (converted from v2); recalibrate when convenient",
                         key=f"pump_cal:{pump}")
        ctx.event("INFO", "preflight", "Preflight report", thermistors=report, ocv_V=ocv, problems=problems)
        if problems:
            raise Fault("Preflight failed: " + "; ".join(problems))
        return {"ocv_V": ocv, "thermistors": report}


# --------------------------------------------------------------------------- pumps

class SetFlow(Step):
    kind = "set_flow"

    def __init__(self, a_ml_min: float, b_ml_min: float, label: str | None = None):
        super().__init__(label or ("Pumps off" if a_ml_min == b_ml_min == 0 else
                                   f"Flow {a_ml_min:g}/{b_ml_min:g} mL/min"))
        self.a, self.b = a_ml_min, b_ml_min

    def params(self):
        return {"A_ml_min": self.a, "B_ml_min": self.b}

    def rule(self):
        return "immediate"

    def estimate(self, p):
        try:
            ca, cb = p.pump_commands(self.a, self.b)
        except ValueError as e:
            p.problem(str(e))
            return
        for pump, c in (("A", ca), ("B", cb)):
            if c.extrapolated:
                p.warning(f"Pump {pump}: {c.flow_ml_min:g} mL/min is outside its calibrated range (extrapolated)")
            if 0 < c.flow_ml_min < p.cfg.pumps.min_ml_min:
                p.warning(f"Pump {pump}: {c.flow_ml_min:g} mL/min is below the pump's minimum")
        p.flow = (self.a, self.b)

    def run(self, ctx):
        before = ctx.t_run()
        ca, cb = ctx.station.set_flow(self.a, self.b)
        ctx.event("INFO", "flow", self.label, A_ml_min=self.a, B_ml_min=self.b, A_mA=ca.mA, B_mA=cb.mA,
                  command_s=ctx.t_run() - before, physical_flow_verified=False)
        for pump, c in (("A", ca), ("B", cb)):
            if c.extrapolated:
                ctx.warn(f"Pump {pump}: {c.flow_ml_min:g} mL/min is outside its calibrated range",
                         key=f"extrapolated:{pump}:{c.flow_ml_min:g}")
        return {"A_mA": ca.mA, "B_mA": cb.mA}


class SetPumpCurrent(Step):
    """Raw 4-20 mA command, bypassing the flow calibration. Manual tab / pump calibration only."""
    kind = "set_pump_mA"

    def __init__(self, a_mA: float, b_mA: float):
        super().__init__(f"Pump current {a_mA:g}/{b_mA:g} mA")
        self.a, self.b = a_mA, b_mA

    def params(self):
        return {"A_mA": self.a, "B_mA": self.b}

    def rule(self):
        return "immediate"

    def run(self, ctx):
        ctx.station.set_pump_mA(self.a, self.b)
        ctx.event("INFO", "pump_mA", self.label, A_mA=self.a, B_mA=self.b, calibration_bypassed=True)
        return {"A_mA": self.a, "B_mA": self.b}


# --------------------------------------------------------------------------- zero-current waits

class Hold(Step):
    """Timed observation at zero current. Not an equilibrium test."""
    kind = "hold"

    def __init__(self, duration_s: float, label: str, baseline_window_s: float | None = None):
        super().__init__(label)
        self.duration_s, self.baseline_window_s = duration_s, baseline_window_s

    def params(self):
        return {"duration_s": self.duration_s, "baseline_window_s": self.baseline_window_s}

    def rule(self):
        extra = f"; baseline from final {_mins(self.baseline_window_s)}" if self.baseline_window_s else ""
        return f"fixed {_mins(self.duration_s)}{extra}"

    def estimate(self, p):
        p.add_time(self.duration_s)

    def run(self, ctx):
        ctx.station.pot.start_ocv(self.duration_s + OCV_MARGIN_S)
        start, since = ctx.clock.now(), ctx.t_run()
        while (elapsed := ctx.clock.now() - start) < self.duration_s:
            ctx.tick(f"{_mins(self.duration_s - elapsed)} left")
        ctx.station.pot.stop()
        if not self.baseline_window_s:
            return {}
        rows = ctx.window(self.baseline_window_s, since)
        keys = [f"T_{n}_C" for n in THERMISTOR_NAMES] + ["dT_A_K", "dT_B_K"]
        t = [r["t_run_s"] for r in rows]
        result = {"means": {k: statistics.mean(r[k] for r in rows) for k in keys},
                  "slopes_per_min": {k: trend(t, [r[k] for r in rows])[0] for k in keys},
                  "samples": len(rows), "auto_zeroed": False}
        ctx.baselines["pre_pump"] = result["means"]
        return result


class Equilibrate(Step):
    """Zero current until temperatures are stable, after a minimum wait; give up at timeout."""
    kind = "equilibrate"

    def __init__(self, timing: EquilibrateTiming, label: str, capture_baseline: bool):
        super().__init__(label)
        self.t, self.capture_baseline = timing, capture_baseline

    def params(self):
        return {"min_s": self.t.min_s, "timeout_s": self.t.timeout_s, "on_timeout": self.t.on_timeout,
                "capture_baseline": self.capture_baseline}

    def rule(self):
        return f"stable after ≥ {_mins(self.t.min_s)}; give up at {_mins(self.t.timeout_s)} ({self.t.on_timeout})"

    def estimate(self, p):
        st = p.cfg.stability
        if self.t.timeout_s < st.window_s + st.hold_s:
            p.problem(f"{self.label}: timeout {self.t.timeout_s:g} s can't fit the stability window "
                      f"+ hold ({st.window_s + st.hold_s:g} s)")
        p.add_time(max(self.t.min_s, st.window_s + st.hold_s), self.t.timeout_s)

    def run(self, ctx):
        st = ctx.cfg.stability
        tests = [("dT_A_K", st.slope_K_min), ("dT_B_K", st.slope_K_min)]
        tests += [(f"T_{n}_C", st.slope_K_min) for n in THERMISTOR_NAMES if n != "ambient"]
        ctx.station.pot.start_ocv(self.t.timeout_s + OCV_MARGIN_S)
        start, self._since = ctx.clock.now(), ctx.t_run()
        good_since = None
        reason = "starting"
        try:
            while (elapsed := ctx.clock.now() - start) < self.t.timeout_s:
                if elapsed < self.t.min_s:
                    status = f"min wait {_mins(elapsed)}/{_mins(self.t.min_s)}; {reason}"
                elif good_since is not None:
                    status = f"stable, holding {ctx.clock.now() - good_since:.0f}/{st.hold_s:g} s"
                else:
                    status = f"waiting for stability; {reason}"
                ctx.tick(status)
                ok, reason = stable(ctx.window(st.window_s, self._since), tests, window_s=st.window_s,
                                    noise_limit=st.noise_K, max_gap_s=ctx.cfg.limits.max_sample_gap_s)
                good_since = (good_since if good_since is not None else ctx.clock.now()) if ok else None
                if (ctx.clock.now() - start >= self.t.min_s and good_since is not None
                        and ctx.clock.now() - good_since >= st.hold_s):
                    return self._result(ctx, True, ctx.clock.now() - start, tests)
        finally:
            ctx.station.pot.stop()
        result = self._result(ctx, False, ctx.clock.now() - start, tests, reason)
        if self.t.on_timeout == "abort":
            raise Fault(f"{self.label}: thermal equilibrium timeout ({reason})")
        ctx.warn(f"{self.label}: no thermal equilibrium after {_mins(self.t.timeout_s)}; continuing ({reason})",
                 key=f"eq_timeout:{ctx.step_idx}")
        return result

    def _result(self, ctx, stable_, wait_s, tests, reason=""):
        rows = ctx.window(ctx.cfg.stability.window_s, self._since)
        t = [r["t_run_s"] for r in rows]
        slopes = {k: trend(t, [r[k] for r in rows])[0] for k, _ in tests}
        dT = {k: statistics.mean(r[k] for r in rows) for k in ("dT_A_K", "dT_B_K")}
        if self.capture_baseline:
            ctx.baselines["dT"] = dT
        return {"stable": stable_, "wait_s": wait_s, "baseline_dT": dT, "slopes_per_min": slopes,
                "reason": reason, "baseline_updated": self.capture_baseline}


# --------------------------------------------------------------------------- current

class ConstantCurrent(Step):
    """Constant current for a fixed time, or until the net charge reaches a target.

    A fixed time is enforced by the potentiostat itself. A charge target is
    closed-loop on the MEASURED charge (the same integral that defines Q and SOC):
    the end time is re-predicted from the measured average current after every
    scan, and when it falls before the next scan the engine waits for that exact
    moment and stops the current. Ending on the commanded current instead left a
    residual whenever the reading and the command disagree (a 7 mA offset at
    1 A over a 35 min half-cycle is ~15 C). The instrument still carries a
    backstop duration (plan + 5 % + 60 s) and the cell-voltage limits.
    """
    kind = "constant_current"
    BACKSTOP_FRACTION = 0.05     # charge target: instrument timeout = plan x (1 + this) + BACKSTOP_S
    BACKSTOP_S = 60.0
    STOP_GUARD_S = 2.0           # stop without scanning if the target falls this close after the next scan

    def __init__(self, current_A: float, label: str, duration_s: float | None = None,
                 return_to_charge_C: float | None = None, tolerance_C: float = 1.0):
        if (duration_s is None) == (return_to_charge_C is None):
            raise ValueError("give exactly one of duration_s or return_to_charge_C")
        super().__init__(label)
        self.current_A, self.duration_s = current_A, duration_s
        self.target, self.tolerance_C = return_to_charge_C, tolerance_C

    def params(self):
        return {"current_A": self.current_A, "duration_s": self.duration_s,
                "return_to_charge_C": self.target, "tolerance_C": self.tolerance_C}

    def rule(self):
        if self.target is not None:
            return (f"{self.current_A:+.3f} A until measured net charge = {self.target:g} C "
                    f"(±{self.tolerance_C:g} C)")
        return f"{self.current_A:+.3f} A for {_mins(self.duration_s)}"

    def estimate(self, p):
        if abs(self.current_A) > p.cfg.limits.max_current_A:
            p.problem(f"{self.label}: {abs(self.current_A):g} A exceeds max_current_A {p.cfg.limits.max_current_A:g}")
        if self.target is not None:
            dq = self.target - p.charge
            if dq * self.current_A < 0:
                p.problem(f"{self.label}: current sign moves charge away from the target")
            seconds = abs(dq / self.current_A)
        else:
            seconds, dq = self.duration_s, self.current_A * self.duration_s
            if self.tolerance_C >= abs(dq):
                p.problem(f"{self.label}: charge tolerance {self.tolerance_C:g} C is not smaller than its charge")
        p.add_time(seconds)
        p.add_charge(dq, self.label)

    def run(self, ctx):
        pot = ctx.station.pot
        lim = ctx.cfg.limits
        q_start = ctx.charge.charge_C
        if self.target is not None:
            planned = (self.target - q_start) / self.current_A
            if planned <= 0:
                ctx.event("INFO", "skip", f"{self.label}: already at target charge")
                return {"charge_C": q_start, "duration_s": 0.0, "stop_reason": "already_balanced"}
            duration = planned * (1 + self.BACKSTOP_FRACTION) + self.BACKSTOP_S
        else:
            planned = duration = self.duration_s
        pot.start_cp(self.current_A, duration, lim.cell_voltage_min_V, lim.cell_voltage_max_V)
        start = ctx.clock.now()
        ctx.current_started(self.current_A)
        end = start + duration                  # when the instrument stops by itself
        stop_at = start + planned               # charge target: refined from measured current
        on_target = False
        try:
            while True:
                if self.target is not None:
                    stop_at = self._predict_stop(ctx, start, q_start, stop_at, end)
                    if stop_at <= ctx.next_sample + self.STOP_GUARD_S:
                        ctx.wait_until(stop_at)
                        if pot.running():
                            pot.stop()
                            on_target = True
                        break
                left = (stop_at if self.target is not None else end) - ctx.clock.now()
                ctx.tick(f"{self.current_A:+.3f} A, {_mins(max(left, 0))} left, Q = {ctx.charge.charge_C:+.2f} C",
                         wake_at=end + 0.5)
                if not pot.running():
                    break
        finally:
            pot.stop()
            ctx.current_stopped()
            ctx.drain_potentiostat()
        reason = "charge_target" if on_target else (pot.stop_reason() or "stopped")
        result = {"charge_C": ctx.charge.charge_C - q_start, "net_charge_C": ctx.charge.charge_C,
                  "duration_s": ctx.clock.now() - start, "planned_s": planned, "stop_reason": reason}
        if reason == "voltage_limit":
            raise Fault(f"{self.label}: cell voltage limit reached; potentiostat stopped the current")
        if reason == "overload":
            raise Fault(f"{self.label}: potentiostat reported saturation/overflow and was stopped; "
                        "check the cell leads before applying current again")
        if self.target is not None:
            residual = ctx.charge.charge_C - self.target
            if abs(residual) > self.tolerance_C:
                raise Fault(f"{self.label}: charge residual {residual:+.3f} C exceeds ±{self.tolerance_C:g} C "
                            f"(stopped by: {reason})")
            i_meas = result["charge_C"] / result["duration_s"] if result["duration_s"] > 0 else 0.0
            result["I_measured_avg_A"] = i_meas
            offset = i_meas - self.current_A
            if abs(offset) > 0.005 * abs(self.current_A) + 1e-3:
                ctx.warn(f"{self.label}: measured current averaged {i_meas:+.4f} A for a {self.current_A:+.4f} A "
                         f"command ({offset * 1000:+.1f} mA); return balanced on the measured charge",
                         key="current_reading_offset")
        return result

    def _predict_stop(self, ctx, start: float, q_start: float, previous: float, end: float) -> float:
        """When the measured net charge will reach the target, from this step's measured average current.
        Keeps the previous estimate until there is a sensible reading."""
        t_last = ctx.charge.last_t
        if t_last is None or t_last <= start + 1.0:
            return min(previous, end)
        i_meas = (ctx.charge.charge_C - q_start) / (t_last - start)
        if i_meas * self.current_A <= 0 or abs(i_meas) < 0.5 * abs(self.current_A):
            return min(previous, end)            # nonsense reading: the backstop and residual check still apply
        return min(t_last + (self.target - ctx.charge.charge_C) / i_meas, end)


# --------------------------------------------------------------------------- EIS

class Eis(Step):
    """PEIS at OCV. Informational only: a bad spectrum logs a warning, never a fault."""
    kind = "eis"

    def __init__(self, settings: EisSettings, label: str = "EIS at OCV"):
        super().__init__(label)
        self.s = settings
        self.freqs = frequencies(settings.f_high_Hz, settings.f_low_Hz, settings.points_per_decade)
        self.sweep_s = sweep_duration_s(settings.f_high_Hz, settings.f_low_Hz, settings.points_per_decade)

    def params(self):
        return {"f_high_Hz": self.s.f_high_Hz, "f_low_Hz": self.s.f_low_Hz,
                "amplitude_mV": self.s.amplitude_mV, "points": len(self.freqs),
                "ocv_min_s": self.s.ocv_min_s, "ocv_timeout_s": self.s.ocv_timeout_s}

    def rule(self):
        return (f"OCV stable (≤ {_mins(self.s.ocv_timeout_s)}), then {self.s.f_high_Hz / 1000:g} kHz–"
                f"{self.s.f_low_Hz:g} Hz sweep, ~{_mins(self.sweep_s)}")

    def estimate(self, p):
        p.add_time(self.s.ocv_min_s + self.sweep_s, self.s.ocv_timeout_s + self.sweep_s)

    def run(self, ctx):
        pot = ctx.station.pot
        o = ctx.cfg.ocv_stability
        pot.start_ocv(self.s.ocv_timeout_s + OCV_MARGIN_S)
        start, since, good_since, reason, ocv_ok = ctx.clock.now(), ctx.t_run(), None, "starting", False
        while ctx.clock.now() - start < self.s.ocv_timeout_s:
            ctx.tick(f"waiting for stable OCV; {reason}")
            ok, reason = stable(ctx.window(o.window_s, since), [("V_agilent_V", o.slope_V_min)], window_s=o.window_s,
                                noise_limit=o.noise_V, max_gap_s=ctx.cfg.limits.max_sample_gap_s)
            good_since = (good_since if good_since is not None else ctx.clock.now()) if ok else None
            if (ctx.clock.now() - start >= self.s.ocv_min_s and good_since is not None
                    and ctx.clock.now() - good_since >= o.hold_s):
                ocv_ok = True
                break
        pot.stop()
        if not ocv_ok:
            ctx.warn(f"{self.label} skipped: OCV did not stabilize ({reason})", key=f"eis_skip:{ctx.step_idx}")
            return {"skipped": True, "reason": reason}

        ocv = ctx.history[-1]["V_agilent_V"]
        pot.start_peis(self.freqs, self.s.amplitude_mV / 1000)
        try:
            while pot.running():
                ctx.tick("EIS sweep")
        finally:
            pot.stop()
            ctx.drain_potentiostat()
        spectrum = pot.spectrum()
        ctx.store.write_eis(ctx.step_idx, spectrum)
        last = ctx.history[-1]
        cell_T = statistics.mean(last[f"T_{n}_C"] for n in ("sideA_inlet", "sideA_outlet", "sideB_inlet", "sideB_outlet"))
        result = {"points": len(spectrum), "ocv_V": ocv, "cell_T_C": cell_T,
                  "flow_A_ml_min": last["flow_A_ml_min"], "flow_B_ml_min": last["flow_B_ml_min"],
                  "soc_A": last["soc_A"], "soc_B": last["soc_B"]}
        try:
            hfr, crossed = hfr_from_spectrum(spectrum)
            r_total = low_freq_resistance(spectrum)
            result.update(hfr_ohm=hfr, hfr_from_crossing=crossed, asr_ohm_cm2=hfr * ctx.recipe.area_cm2,
                          r_total_ohm=r_total, r_pol_ohm=r_total - hfr)
            if not crossed:
                ctx.warn("EIS: no inductive crossing; HFR taken at the highest frequency", key="hfr_no_crossing")
        except Exception as e:
            ctx.warn(f"{self.label}: analysis failed ({e})", key=f"eis_analysis:{ctx.step_idx}")
            result["analysis_failed"] = str(e)
        return result
