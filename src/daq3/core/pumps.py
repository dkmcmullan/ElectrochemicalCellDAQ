"""Pump calibration: requested flow [mL/min] <-> 4-20 mA command.

The calibration file maps commanded current to the pump's display reading.
It is not an independent flow measurement. Points between calibration rows are
interpolated linearly. Outside the calibrated range the nearest end segment is
extended and the result is flagged as extrapolated. Zero flow sends stop_mA
(both pumps stop at <= 4 mA).
"""
from __future__ import annotations

import csv
import hashlib
import math
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class PumpCurve:
    pump: str                                  # "A" or "B"
    points: tuple[tuple[float, float], ...]    # (flow_ml_min, mA), flow strictly increasing
    status: str                                # "exact" | "provisional" | "measured"

    @property
    def flow_range(self) -> tuple[float, float]:
        return self.points[0][0], self.points[-1][0]


@dataclass(frozen=True)
class PumpCommand:
    flow_ml_min: float
    mA: float
    extrapolated: bool


def load_pump_calibration(path: Path) -> tuple[dict[str, PumpCurve], str]:
    raw = Path(path).read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    rows = list(csv.DictReader(raw.decode("utf-8-sig").splitlines()))
    curves = {}
    for pump in ("A", "B"):
        rr = [r for r in rows if r["pump"] == pump]
        if len(rr) < 2:
            raise ValueError(f"{path.name}: pump {pump} needs at least two calibration points")
        pts = sorted((float(r["flow_ml_min_display"]), float(r["mA"])) for r in rr)
        if any(b[0] <= a[0] or b[1] <= a[1] for a, b in zip(pts, pts[1:])):
            raise ValueError(f"{path.name}: pump {pump} calibration is not strictly increasing")
        if any(not 4.0 < mA <= 20.0 for _, mA in pts):
            raise ValueError(f"{path.name}: pump {pump} has a point outside 4-20 mA")
        statuses = {r.get("status", "measured") for r in rr}
        status = "provisional" if "provisional" in statuses else statuses.pop()
        curves[pump] = PumpCurve(pump, tuple(pts), status)
    return curves, sha


def flow_to_mA(curve: PumpCurve, flow: float, *, stop_mA: float, max_mA: float,
               full_scale_ml_min: float) -> PumpCommand:
    if not math.isfinite(flow) or flow < 0:
        raise ValueError(f"Pump {curve.pump}: invalid flow {flow!r}")
    if flow == 0:
        return PumpCommand(0.0, stop_mA, False)
    if flow > full_scale_ml_min:
        raise ValueError(f"Pump {curve.pump}: {flow:g} mL/min exceeds full scale {full_scale_ml_min:g}")
    pts = curve.points
    lo, hi = curve.flow_range
    # pick the segment that contains the flow, or the nearest end segment
    i = next((k for k in range(1, len(pts)) if flow <= pts[k][0]), len(pts) - 1)
    (f0, m0), (f1, m1) = pts[i - 1], pts[i]
    mA = m0 + (m1 - m0) * (flow - f0) / (f1 - f0)
    if not 4.0 < mA <= max_mA:
        raise ValueError(f"Pump {curve.pump}: {flow:g} mL/min needs {mA:.3f} mA, outside (4, {max_mA:g}] mA")
    return PumpCommand(flow, mA, not lo <= flow <= hi)


def mA_to_flow(curve: PumpCurve, mA: float) -> float:
    """Inverse mapping (display flow for a given current). Used by the fake pumps."""
    if mA <= 4.0:
        return 0.0
    pts = curve.points
    i = next((k for k in range(1, len(pts)) if mA <= pts[k][1]), len(pts) - 1)
    (f0, m0), (f1, m1) = pts[i - 1], pts[i]
    return max(0.0, f0 + (f1 - f0) * (mA - m0) / (m1 - m0))


CSV_FIELDS = ("pump", "mA", "flow_ml_min_display", "n_readings", "status", "conversion",
              "source_file", "source_sha256", "source_command_V", "source_mode")


def write_pump_calibration(path: Path, readings: list[tuple[str, float, float]], source: str) -> dict[str, PumpCurve]:
    """Write a measured calibration from (pump, mA, display flow) readings.

    Readings at the same current are averaged (up and down sweeps together). The
    result must be strictly increasing for each pump, or nothing is written.
    """
    groups: dict[tuple[str, float], list[float]] = {}
    for pump, mA, flow in readings:
        if pump not in ("A", "B") or not (math.isfinite(mA) and math.isfinite(flow)):
            raise ValueError(f"Bad reading {pump!r} {mA!r} mA {flow!r} mL/min")
        groups.setdefault((pump, round(mA, 6)), []).append(flow)
    rows = [{"pump": pump, "mA": f"{mA:.6f}", "flow_ml_min_display": f"{sum(v) / len(v):.4f}",
             "n_readings": len(v), "status": "measured", "conversion": "direct mA command (pump display)",
             "source_file": source, "source_sha256": "", "source_command_V": "", "source_mode": "CURRENT"}
            for (pump, mA), v in sorted(groups.items())]
    for pump in ("A", "B"):
        pts = sorted((float(r["mA"]), float(r["flow_ml_min_display"])) for r in rows if r["pump"] == pump)
        if len(pts) < 2:
            raise ValueError(f"Pump {pump}: need readings at two or more currents")
        if any(b[1] <= a[1] for a, b in zip(pts, pts[1:])):
            raise ValueError(f"Pump {pump}: display flow doesn't increase with current: {pts}")
    with Path(path).open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        w.writeheader()
        w.writerows(rows)
    return load_pump_calibration(Path(path))[0]
