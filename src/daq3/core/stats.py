"""Trend and stability tests on recent samples (same math as v2 Controller.stable)."""
from __future__ import annotations

import math
from typing import Sequence


def trend(t: Sequence[float], y: Sequence[float]) -> tuple[float, float]:
    """Least-squares slope [units/min] and RMS detrended noise. (inf, inf) if unusable."""
    n = len(t)
    if n < 3 or n != len(y) or not all(math.isfinite(v) for v in y):
        return math.inf, math.inf
    tm = sum(t) / n
    ym = sum(y) / n
    den = sum((x - tm) ** 2 for x in t)
    if den <= 0:
        return math.inf, math.inf
    slope = sum((x - tm) * (v - ym) for x, v in zip(t, y)) / den
    noise = math.sqrt(sum((v - ym - slope * (x - tm)) ** 2 for x, v in zip(t, y)) / n)
    return slope * 60.0, noise


def window(rows: Sequence[dict], seconds: float, time_key: str = "t_run_s") -> list[dict]:
    """Rows inside the last `seconds`, anchored to the newest row.

    Includes the last row at or before the window start, so a full window is
    available as soon as the data span it (as in v2).
    """
    if not rows:
        return []
    cutoff = rows[-1][time_key] - seconds
    start = 0
    for k in range(len(rows) - 1, -1, -1):
        if rows[k][time_key] <= cutoff:
            start = k
            break
    return list(rows[start:])


def stable(rows: Sequence[dict], tests: Sequence[tuple[str, float]], *, window_s: float,
           noise_limit: float, max_gap_s: float, time_key: str = "t_run_s") -> tuple[bool, str]:
    """Do all (key, slope_limit_per_min) pass over a full window? Returns (ok, reason)."""
    if len(rows) < 3 or rows[-1][time_key] - rows[0][time_key] < window_s - 1e-7:
        return False, "collecting full window"
    gaps = [b[time_key] - a[time_key] for a, b in zip(rows, rows[1:])]
    if max(gaps) > max_gap_s:
        return False, "measurement gap in window"
    t = [r[time_key] for r in rows]
    failures = []
    for key, limit in tests:
        slope, noise = trend(t, [r[key] for r in rows])
        if not (math.isfinite(slope) and math.isfinite(noise)):
            failures.append(f"{key}: invalid samples")
        elif abs(slope) > limit or noise > noise_limit:
            failures.append(f"{key} slope {slope:+.4f}/{limit:g} per min, noise {noise:.4f}/{noise_limit:g}")
    if failures:
        return False, "; ".join(failures)
    return True, "criteria passing"
