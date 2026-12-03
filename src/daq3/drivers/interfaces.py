"""What every instrument driver must provide. Real and fake drivers implement the same methods.

Rules for drivers:
  * Import vendor libraries inside connect(), never at module import, so a dev
    machine without NI/BioLogic/VISA software can still import everything.
  * stop() must be safe to call at any time, any number of times.
  * Timestamps are on the engine clock passed in at construction.
"""
from __future__ import annotations

from typing import Protocol

from daq3.core.measurements import EisPoint, PotPoint


class Potentiostat(Protocol):
    """BioLogic VSP-300 (+ booster). Runs one technique at a time."""

    def connect(self) -> dict: ...                       # identity / firmware info
    def start_ocv(self, max_s: float) -> None: ...       # zero current, record Ewe
    def start_cp(self, current_A: float, duration_s: float,
                 v_min: float, v_max: float) -> None: ...  # instrument enforces duration + limits
    def start_peis(self, freqs_Hz: list[float], amplitude_V: float) -> None: ...
    def stop(self) -> None: ...
    def running(self) -> bool: ...
    def stop_reason(self) -> str: ...                    # "duration" | "voltage_limit" | "stopped" | ""
    def poll(self) -> list[PotPoint]: ...                # new points since the last poll
    def spectrum(self) -> list[EisPoint]: ...            # after a PEIS technique ends
    def close(self) -> None: ...


class Scanner(Protocol):
    """Agilent 34972A: 4-wire thermistors + cell voltage, one scan per call."""

    def connect(self) -> dict: ...
    def read(self) -> dict[str, float]: ...              # {"R_<thermistor name>": ohm, "V_cell": volts}
    def close(self) -> None: ...


class Pumps(Protocol):
    """cDAQ current-output card driving both pumps (4-20 mA)."""

    def connect(self) -> dict: ...
    def set_mA(self, a_mA: float, b_mA: float) -> None: ...
    def stop(self) -> None: ...                          # writes the stop current to both
    def close(self) -> None: ...
