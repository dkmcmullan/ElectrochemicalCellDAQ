"""Per-scan safety checks. Faults end the run; warnings are logged and the run continues.

Hardware protection comes first: every constant-current technique carries the
cell-voltage limits, so the potentiostat stops itself. These software checks
are the second layer.
"""
from __future__ import annotations

import math

from daq3.core.config import Limits, THERMISTOR_NAMES


def _v(x: float) -> str:
    return f"{x:+.4f} V" if math.isfinite(x) else "no reading"


def check(s: dict, lim: Limits, *, current_cmd: float, current_on_for_s: float,
          gap_s: float, sample_interval_s: float) -> tuple[list[str], list[tuple[str, str]]]:
    """Returns (faults, warnings). Each warning is (key, message); the key de-duplicates it."""
    faults: list[str] = []
    warnings: list[tuple[str, str]] = []

    for name in THERMISTOR_NAMES:
        t = s[f"T_{name}_C"]
        if not math.isfinite(t):
            faults.append(f"{name} thermistor reading invalid (open/short?)")
        elif not lim.temperature_min_C <= t <= lim.temperature_max_C:
            faults.append(f"{name} temperature {t:.2f} °C outside "
                          f"[{lim.temperature_min_C:g}, {lim.temperature_max_C:g}]")

    v = s["V_agilent_V"]
    vv = s["V_vsp_V"]
    both = f"(Agilent {_v(v)}, potentiostat {_v(vv)})"
    if not math.isfinite(v):
        faults.append(f"Agilent cell voltage invalid: read {v!r}; potentiostat reads {_v(vv)}")
    elif not lim.cell_voltage_min_V <= v <= lim.cell_voltage_max_V:
        faults.append(f"cell voltage outside [{lim.cell_voltage_min_V:g}, {lim.cell_voltage_max_V:g}] V {both}")

    for side in ("A", "B"):
        soc = s[f"soc_{side}"]
        if math.isfinite(soc) and not lim.soc_min <= soc <= lim.soc_max:
            faults.append(f"SOC {side} {soc:.3f} outside [{lim.soc_min:g}, {lim.soc_max:g}]")

    if current_cmd:
        if gap_s > lim.max_sample_gap_s:
            faults.append(f"{gap_s:.1f} s between scans while current is on (limit {lim.max_sample_gap_s:g} s)")
        i = s["I_A"]
        tol = max(lim.current_tracking_abs_A, abs(current_cmd) * lim.current_tracking_frac)
        if current_on_for_s > lim.current_tracking_grace_s and (not math.isfinite(i) or abs(i - current_cmd) > tol):
            faults.append(f"measured current {i:+.4f} A does not track command {current_cmd:+.4f} A")
    elif gap_s > lim.max_sample_gap_s:
        warnings.append(("sample_gap", f"{gap_s:.1f} s between scans (limit {lim.max_sample_gap_s:g} s)"))

    if math.isfinite(v) and math.isfinite(vv) and abs(vv - v) > lim.voltage_agreement_V and not current_cmd:
        warnings.append(("voltage_agreement",
                         f"VSP and Agilent cell voltages disagree by {1000 * (vv - v):+.1f} mV at zero current "
                         f"{both}; warning limit ±{1000 * lim.voltage_agreement_V:g} mV"))

    if s["scan_s"] > sample_interval_s:
        warnings.append(("slow_scan", f"scan took {s['scan_s']:.1f} s, longer than the {sample_interval_s:g} s interval"))
    return faults, warnings
