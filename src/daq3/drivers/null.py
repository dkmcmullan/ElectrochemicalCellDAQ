"""A stand-in for an absent potentiostat (station.toml: potentiostat = "none").

Lets the bench run temperatures and pumps with no potentiostat attached: OCV
requests do nothing, and anything that would drive current is refused.
"""
from __future__ import annotations

from daq3.core.measurements import EisPoint, PotPoint


class NoPotentiostat:
    def connect(self) -> dict:
        return {"potentiostat": "none (station.toml: potentiostat = \"none\")"}

    def start_ocv(self, max_s: float) -> None:
        pass

    def start_cp(self, current_A, duration_s, v_min, v_max) -> None:
        raise RuntimeError("No potentiostat configured, so current can't be applied")

    def start_peis(self, freqs_Hz, amplitude_V) -> None:
        raise RuntimeError("No potentiostat configured, so EIS can't run")

    def stop(self) -> None:
        pass

    def running(self) -> bool:
        return False

    def stop_reason(self) -> str:
        return ""

    def poll(self) -> list[PotPoint]:
        return []

    def spectrum(self) -> list[EisPoint]:
        return []

    def close(self) -> None:
        pass
