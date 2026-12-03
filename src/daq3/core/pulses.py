"""Find current pulses in a run and compute per-pulse thermal and electrical metrics.

Pure functions on plain lists/dicts (the rows that store.reader returns).
"""
from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field


@dataclass
class Pulse:
    number: int                 # 1, 2, ... in time order (long pulses only)
    step_idx: int
    label: str
    onset_s: float              # run time when current turned on
    end_s: float                # run time when current turned off
    current_A: float
    window_end_s: float         # next long pulse's onset, or end of data (short probes stay in the window)
    flow_A: float = math.nan
    flow_B: float = math.nan
    preceding_stable: bool | None = None
    metrics: dict = field(default_factory=dict)

    @property
    def duration_s(self) -> float:
        return self.end_s - self.onset_s

    @property
    def tag(self) -> str:
        return f"#{self.number} {self.flow_A:g} mL/min, {self.current_A:+.2f} A"


def find_pulses(steps: list[dict], samples: list[dict], min_duration_s: float = 300.0) -> list[Pulse]:
    """Constant-current steps at least min_duration_s long (ASR probes and balancing are skipped)."""
    cc = [s for s in steps if s["kind"] == "constant_current"
          and s.get("started_run_s") is not None and s.get("ended_run_s") is not None]
    onsets = sorted(s["started_run_s"] for s in cc if s["ended_run_s"] - s["started_run_s"] >= min_duration_s)
    t_last = samples[-1]["t_run_s"] if samples else math.inf
    pulses = []
    for s in sorted(cc, key=lambda s: s["started_run_s"]):
        dur = s["ended_run_s"] - s["started_run_s"]
        if dur < min_duration_s:
            continue
        current = (s.get("params") or {}).get("current_A")
        if current is None or not math.isfinite(current):
            continue
        later = [t for t in onsets if t > s["started_run_s"] + 1]
        p = Pulse(len(pulses) + 1, s["idx"], s["label"], s["started_run_s"], s["ended_run_s"], current,
                  min(later[0] if later else math.inf, t_last))
        before = [r for r in samples if r["t_run_s"] <= p.onset_s]
        if before:
            p.flow_A, p.flow_B = before[-1].get("flow_A_ml_min", math.nan), before[-1].get("flow_B_ml_min", math.nan)
        prior_eq = [x for x in steps if x["kind"] == "equilibrate" and x["idx"] < s["idx"] and x.get("result")]
        if prior_eq:
            p.preceding_stable = bool(prior_eq[-1]["result"].get("stable"))
        pulses.append(p)
    return pulses


def _vals(samples, key, t0, t1):
    return [r[key] for r in samples if t0 <= r["t_run_s"] < t1
            and r.get(key) is not None and math.isfinite(r[key])]


def _mean(v):
    return statistics.mean(v) if v else math.nan


def aligned(samples: list[dict], p: Pulse, key: str, pre_s: float = 600.0, baseline_s: float = 300.0):
    """(minutes since onset, value - pre-onset baseline) from onset - pre_s to the next pulse."""
    base = _mean(_vals(samples, key, p.onset_s - baseline_s, p.onset_s))
    xs, ys = [], []
    for r in samples:
        t = r["t_run_s"]
        if p.onset_s - pre_s <= t < p.window_end_s:
            v = r.get(key)
            xs.append((t - p.onset_s) / 60)
            ys.append(v - base if v is not None and math.isfinite(v) else math.nan)   # NaN breaks the line
    return xs, ys, base


def pulse_metrics(samples: list[dict], p: Pulse, area_cm2: float, baseline_s: float = 300.0,
                  plateau_s: float = 300.0, fixed_age_s: float = 60.0) -> dict:
    """Per-pulse numbers. ΔT values are relative to the mean of the `baseline_s` before onset.

    plateau  mean over the last min(plateau_s, duration/3) of the pulse
    peak     largest |change| during the pulse
    t63      time to reach 63 % of the plateau. Equals the time constant only if the
             pulse reached steady state; otherwise it's shorter. NaN if the change is
             within 5x the baseline noise.
    R_app    (V - OCV before onset) / I x area, at a fixed age and at the end (Agilent voltage)
    """
    m: dict = {}
    plateau_win = min(plateau_s, p.duration_s / 3)
    for side in ("A", "B"):
        key = f"dT_{side}_K"
        base_vals = _vals(samples, key, p.onset_s - baseline_s, p.onset_s)
        base = _mean(base_vals)
        noise = statistics.pstdev(base_vals) if len(base_vals) > 2 else math.nan
        during = [(r["t_run_s"], r[key] - base) for r in samples
                  if p.onset_s <= r["t_run_s"] <= p.end_s and r.get(key) is not None and math.isfinite(r[key])]
        plateau = _mean(_vals(samples, key, p.end_s - plateau_win, p.end_s + 1e-9)) - base
        peak = max((d for _, d in during), key=abs, default=math.nan)
        tau = math.nan
        if during and math.isfinite(plateau) and math.isfinite(noise) and abs(plateau) > 5 * max(noise, 1e-4):
            target = 0.632 * plateau
            for t, d in during:
                if (d - target) * math.copysign(1, plateau) >= 0:
                    tau = t - p.onset_s
                    break
        m.update({f"baseline_dT_{side}_K": base, f"plateau_dT_{side}_K": plateau,
                  f"peak_dT_{side}_K": peak, f"t63_{side}_s": tau, f"baseline_noise_{side}_K": noise})
    ocv = _mean(_vals(samples, "V_agilent_V", p.onset_s - 60, p.onset_s))
    v_end = _mean(_vals(samples, "V_agilent_V", p.end_s - 60, p.end_s + 1e-9))
    v_fixed = _interp(samples, "V_agilent_V", p.onset_s + fixed_age_s)
    m["ocv_before_V"] = ocv
    m["v_end_V"] = v_end
    m["charge_C"] = p.current_A * p.duration_s
    m[f"R_app_{fixed_age_s:g}s_ohm_cm2"] = area_cm2 * (v_fixed - ocv) / p.current_A
    m["R_app_end_ohm_cm2"] = area_cm2 * (v_end - ocv) / p.current_A
    return m


def _interp(samples, key, t):
    pts = [(r["t_run_s"], r[key]) for r in samples if r.get(key) is not None and math.isfinite(r[key])]
    for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
        if t0 <= t <= t1 and t1 > t0:
            return v0 + (v1 - v0) * (t - t0) / (t1 - t0)
    return math.nan
