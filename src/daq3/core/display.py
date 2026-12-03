"""What the plots show. Defined once; both GUIs and the report draw from it.

One y-axis per panel, always (no twin axes): quantities with different units
get their own panel, stacked on a shared time axis.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Panel:
    title: str
    series: tuple[tuple[str, str], ...]   # (sample column, legend label)
    ylabel: str
    dashed: tuple[str, ...] = ()          # columns drawn as dashed reference lines


PANELS = (
    Panel("Outlet − inlet", (("dT_A_K", "Side A"), ("dT_B_K", "Side B")), "ΔT [K]"),
    Panel("Side A", (("T_sideA_inlet_C", "Inlet"), ("T_sideA_outlet_C", "Outlet"),
                     ("T_sideA_tank_C", "Tank"), ("T_ambient_C", "Ambient")), "T [°C]", ("T_ambient_C",)),
    Panel("Side B", (("T_sideB_inlet_C", "Inlet"), ("T_sideB_outlet_C", "Outlet"),
                     ("T_sideB_tank_C", "Tank"), ("T_ambient_C", "Ambient")), "T [°C]", ("T_ambient_C",)),
    Panel("Cell voltage", (("V_agilent_V", "Agilent"), ("V_vsp_V", "Potentiostat")), "V [V]"),
    Panel("Current", (("I_A", "Measured"),), "I [A]"),
)

# Light-surface colors (validated categorical slots 1-3; neutral for reference lines).
SERIES_COLORS = ("#257de0", "#f47230", "#00b894")
NEUTRAL = "#666666"
TEXT = "#191919"
GRID = "#e6e6e6"
SHADE_NEGATIVE = "#cce3fd"    # current on, negative (blue arm of the diverging pair)
SHADE_POSITIVE = "#fbd3d3"    # current on, positive (red arm)
FLOW_RAMP = ("#84b9f3", "#519ced", "#257de0", "#1b64be", "#0f4a96", "#0e3d7e")  # ordinal blue, light -> dark
