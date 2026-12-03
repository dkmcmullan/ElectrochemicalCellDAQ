"""What the live plots show. Defined once; both GUIs and the report draw from it."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Panel:
    title: str
    left: tuple[str, ...]           # sample columns on the left axis
    left_label: str
    right: tuple[str, ...] = ()     # optional right axis
    right_label: str = ""


PANELS = (
    Panel("Outlet − inlet", ("dT_A_K", "dT_B_K"), "ΔT [K]", ("T_ambient_C",), "Ambient [°C]"),
    Panel("Side A", ("T_sideA_inlet_C", "T_sideA_outlet_C", "T_sideA_tank_C", "T_ambient_C"), "T [°C]"),
    Panel("Side B", ("T_sideB_inlet_C", "T_sideB_outlet_C", "T_sideB_tank_C", "T_ambient_C"), "T [°C]"),
    Panel("Electrical", ("V_vsp_V", "V_agilent_V"), "Cell voltage [V]", ("I_A",), "Current [A]"),
)
