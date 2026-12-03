"""Plain data types shared by every layer (drivers produce them, engine and store consume them)."""
from __future__ import annotations

from dataclasses import dataclass

from daq3.core.config import THERMISTOR_NAMES

# One row per scan (every sample_interval_s). This is the data contract between
# the engine (which fills it), the store (which saves it) and every reader.
SAMPLE_COLUMNS = (
    "t_unix", "t_run_s", "step_idx", "step_kind",
    *(f"R_{n}_ohm" for n in THERMISTOR_NAMES),
    *(f"T_{n}_C" for n in THERMISTOR_NAMES),
    "dT_A_K", "dT_B_K",
    "V_agilent_V", "V_vsp_V", "I_A", "I_cmd_A", "technique",
    "Q_C", "soc_A", "soc_B",
    "flow_A_ml_min", "flow_B_ml_min", "pump_A_mA", "pump_B_mA",
    "scan_s",
)


@dataclass(frozen=True)
class PotPoint:
    """One potentiostat data point, on the ENGINE clock (seconds)."""
    t_s: float
    ewe_V: float
    i_A: float
    technique_id: int      # increments each time a technique starts
    technique: str         # "OCV" | "CP" | "PEIS"


@dataclass(frozen=True)
class EisPoint:
    freq_Hz: float
    re_ohm: float
    im_ohm: float          # Im(Z); capacitive arcs have Im < 0
