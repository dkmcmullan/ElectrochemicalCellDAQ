"""Model-free EIS numbers, computed live after each sweep.

Equivalent-circuit fits (charge transfer vs mass transport) happen in the
report, after the run, so they can be redone without re-measuring.
"""
from __future__ import annotations

import math
from typing import Sequence

from daq3.core.measurements import EisPoint


def frequencies(f_high: float, f_low: float, points_per_decade: int) -> list[float]:
    """Log-spaced sweep from high to low frequency, endpoints included."""
    decades = math.log10(f_high / f_low)
    n = max(2, round(decades * points_per_decade) + 1)
    return [f_high * 10 ** (-decades * k / (n - 1)) for k in range(n)]


def sweep_duration_s(f_high: float, f_low: float, points_per_decade: int) -> float:
    """Rough sweep time: about two periods per frequency, at least 0.5 s each."""
    return sum(max(2.0 / f, 0.5) for f in frequencies(f_high, f_low, points_per_decade))


def hfr_from_spectrum(spectrum: Sequence[EisPoint]) -> tuple[float, bool]:
    """High-frequency resistance: Re(Z) where -Im(Z) crosses zero at high frequency.

    Returns (hfr_ohm, interpolated). If no crossing exists (no inductive tail),
    falls back to Re(Z) at the highest frequency and returns interpolated=False.
    """
    pts = sorted(spectrum, key=lambda p: -p.freq_Hz)          # high -> low
    if not pts:
        raise ValueError("empty spectrum")
    for a, b in zip(pts, pts[1:]):
        if -a.im_ohm <= 0 < -b.im_ohm:                        # inductive -> capacitive
            frac = (-a.im_ohm) / ((-a.im_ohm) - (-b.im_ohm))
            return a.re_ohm + frac * (b.re_ohm - a.re_ohm), True
    return pts[0].re_ohm, False


def low_freq_resistance(spectrum: Sequence[EisPoint]) -> float:
    """Re(Z) at the lowest measured frequency (small-signal DC resistance estimate)."""
    return min(spectrum, key=lambda p: p.freq_Hz).re_ohm
