"""Charge bookkeeping and state of charge. Pure functions, no hardware."""
from __future__ import annotations

from dataclasses import dataclass

from daq3.core.config import Electrolyte
from daq3.core.measurements import PotPoint

FARADAY = 96485.33212  # C/mol


def capacity_C(side: Electrolyte) -> float:
    """Charge needed to move this electrolyte through its full SOC range."""
    return side.concentration_M * side.volume_ml / 1000 * side.n_e * FARADAY


def soc(side: Electrolyte, charge_C: float, current_sign_for_soc_increase: int) -> float:
    """SOC after net charge_C has passed (signed, potentiostat convention)."""
    return side.initial_soc + current_sign_for_soc_increase * charge_C / capacity_C(side)


@dataclass
class ChargeCounter:
    """Integrates the potentiostat's own current stream.

    Trapezoids are only taken between consecutive points of the SAME technique,
    so a current step between techniques is never smeared across the gap.
    Points from a constant-current technique start at its onset and end at its
    end, so the integral equals I x duration even at a 0.2 Hz scan rate.
    """
    charge_C: float = 0.0
    _last_t: float | None = None
    _last_i: float = 0.0
    _last_technique: int | None = None

    @property
    def last_t(self) -> float | None:
        """Time of the newest point integrated so far (engine clock)."""
        return self._last_t

    def add(self, points: list[PotPoint]) -> float:
        """Add new PotPoints; return the charge they contributed."""
        before = self.charge_C
        for p in points:
            if p.technique_id == self._last_technique and self._last_t is not None:
                dt = p.t_s - self._last_t
                if dt < 0:
                    raise RuntimeError("Potentiostat timestamps went backwards")
                self.charge_C += 0.5 * (p.i_A + self._last_i) * dt
            self._last_t, self._last_i, self._last_technique = p.t_s, p.i_A, p.technique_id
        return self.charge_C - before
