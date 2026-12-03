"""Equivalent-circuit fit of a full-cell spectrum, and the health metrics built on it.

Model:  Z = R0 + jωL + (Rct ‖ CPE) + Ws
  R0   ohmic (membrane + electrolyte + contacts)
  Rct  charge transfer (both electrodes' arcs together; this is a full cell)
  CPE  Q, a   double-layer constant phase element: Z = 1 / (Q (jω)^a)
  Ws   finite-length transmissive diffusion ("Warburg short"):
       Z = Rmt · tanh(√(jωτ)) / √(jωτ)   -> mass transport
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from scipy.optimize import least_squares

from daq3.core.measurements import EisPoint

R_GAS = 8.314462618
FARADAY = 96485.33212
NAMES = ("R0", "L", "Rct", "Q", "a", "Rmt", "tau")


def model(params, f):
    r0, l, rct, q, a, rmt, tau = params
    w = 2 * np.pi * np.asarray(f, float)
    jw = 1j * w
    z_ct = 1 / (1 / rct + q * jw ** a)
    s = np.sqrt(jw * tau)
    return r0 + jw * l + z_ct + rmt * _tanh(s) / s


def _tanh(s):
    """Complex tanh that never overflows. Some numpy builds (e.g. on Windows) compute
    tanh through exp() and overflow for Re(s) >~ 355, although tanh -> 1 there.
    Beyond Re(s) = 20, tanh(s) equals 1 to double precision, so use 1 directly."""
    s = np.asarray(s, dtype=complex)
    out = np.ones_like(s)
    small = s.real < 20
    out[small] = np.tanh(s[small])
    return out


@dataclass
class FitResult:
    params: dict
    rel_rms: float       # RMS of |Z_fit - Z| / |Z|
    ok: bool
    message: str


def fit_spectrum(spectrum: list[EisPoint], hfr: float, r_total: float) -> FitResult:
    f = np.array([p.freq_Hz for p in spectrum])
    z = np.array([complex(p.re_ohm, p.im_ohm) for p in spectrum])
    pol = max(r_total - hfr, 1e-6)
    cap = [(p.freq_Hz, -p.im_ohm) for p in spectrum if -p.im_ohm > 0]
    f_apex = max(cap, key=lambda x: x[1])[0] if cap else 10.0
    rct0 = 0.4 * pol
    x0 = np.array([hfr, 1e-8, rct0, 1 / (2 * math.pi * f_apex * rct0), 0.9, 0.6 * pol, 1 / (2 * math.pi * f.min())])
    lo = np.array([0, 0, 1e-7, 1e-6, 0.5, 1e-7, 1e-4])
    hi = np.array([10 * r_total + 1, 1e-4, 10 * r_total + 1, 1e3, 1.0, 10 * r_total + 1, 1e4])
    x0 = np.clip(x0, lo * 1.0001 + 1e-12, hi * 0.9999)
    log_cols = [0, 2, 3, 5, 6]       # fit these in log space (positive, wide range)

    def to_x(p):
        x = p.copy()
        x[log_cols] = np.log(np.maximum(p[log_cols], 1e-12))
        return x

    def to_p(x):
        p = x.copy()
        p[log_cols] = np.exp(x[log_cols])
        return p

    def resid(x):
        d = (model(to_p(x), f) - z) / np.abs(z)          # modulus weighting
        return np.concatenate([d.real, d.imag])

    xl, xh = to_x(lo + 1e-12), to_x(hi)
    try:
        sol = least_squares(resid, np.clip(to_x(x0), xl, xh), bounds=(xl, xh), x_scale="jac", max_nfev=4000)
    except Exception as e:  # noqa: BLE001
        return FitResult({}, math.nan, False, f"fit failed: {e}")
    p = to_p(sol.x)
    rel = float(np.sqrt(np.mean(np.abs(model(p, f) - z) ** 2 / np.abs(z) ** 2)))
    ok = bool(sol.success) and rel < 0.05
    return FitResult(dict(zip(NAMES, map(float, p))), rel, ok,
                     "ok" if ok else f"poor fit (relative RMS {rel:.1%})")


def hfr_at_25C(hfr: float, cell_T_C: float, coeff_per_K: float = 0.02) -> float:
    """Normalize to 25 °C assuming ionic resistance falls ~2 %/K."""
    return hfr * (1 + coeff_per_K * (cell_T_C - 25.0))


def limiting_current_floor_A(r_mt: float, cell_T_C: float, n: int = 2) -> float:
    """Lower bound on the smallest limiting current: I_lim >= RT / (n F R_mt).

    The full-cell R_mt is a sum over every species, dominated by the scarcest one,
    so this bounds the species that would starve first. n = 2 is the conservative
    choice for an iron (n=1) / iodine (n=2) cell.
    """
    return R_GAS * (cell_T_C + 273.15) / (n * FARADAY * r_mt) if r_mt > 0 else math.inf
