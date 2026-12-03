"""Walk a step list before Start: time range, projected charge/SOC, and problems.

This is what the Sequence tab shows. Any problem blocks Start; warnings don't.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from daq3.core.config import Recipe, StationConfig
from daq3.core.electrochem import soc
from daq3.core.pumps import PumpCommand, PumpCurve, flow_to_mA


@dataclass
class PlanRow:
    idx: int
    kind: str
    label: str
    rule: str
    params: dict
    est_min_s: float
    est_max_s: float
    start_min_s: float
    start_max_s: float
    soc_A_after: float
    soc_B_after: float


@dataclass
class Plan:
    cfg: StationConfig
    recipe: Recipe
    pump_curves: dict[str, PumpCurve]
    t_min: float = 0.0
    t_max: float = 0.0
    charge: float = 0.0
    flow: tuple[float, float] = (0.0, 0.0)
    rows: list[PlanRow] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    # used by Step.estimate()
    def add_time(self, lo: float, hi: float | None = None) -> None:
        self.t_min += lo
        self.t_max += lo if hi is None else hi

    def add_charge(self, dq: float, label: str) -> None:
        self.charge += dq
        lim = self.cfg.limits
        for side, value in (("A", self.soc_A), ("B", self.soc_B)):
            if not lim.soc_min < value < lim.soc_max:
                self.problem(f"{label}: projected SOC {side} {value:.3f} outside ({lim.soc_min:g}, {lim.soc_max:g})")

    def pump_commands(self, a: float, b: float) -> tuple[PumpCommand, PumpCommand]:
        p = self.cfg.pumps
        kw = dict(stop_mA=p.stop_mA, max_mA=p.max_mA, full_scale_ml_min=p.full_scale_ml_min)
        return flow_to_mA(self.pump_curves["A"], a, **kw), flow_to_mA(self.pump_curves["B"], b, **kw)

    def problem(self, text: str) -> None:
        if text not in self.problems:
            self.problems.append(text)

    def warning(self, text: str) -> None:
        if text not in self.warnings:
            self.warnings.append(text)

    @property
    def soc_A(self) -> float:
        return soc(self.recipe.side_A, self.charge, self.recipe.current_sign_for_soc_increase)

    @property
    def soc_B(self) -> float:
        return soc(self.recipe.side_B, self.charge, self.recipe.current_sign_for_soc_increase)

    @property
    def ok(self) -> bool:
        return not self.problems


def plan(steps, cfg: StationConfig, recipe: Recipe, pump_curves: dict[str, PumpCurve]) -> Plan:
    p = Plan(cfg, recipe, pump_curves)
    for side, el in (("A", recipe.side_A), ("B", recipe.side_B)):
        if not cfg.limits.soc_min < el.initial_soc < cfg.limits.soc_max:
            p.problem(f"Initial SOC {side} {el.initial_soc:g} is outside the SOC limits")
    for i, step in enumerate(steps):
        t0_min, t0_max = p.t_min, p.t_max
        step.estimate(p)
        p.rows.append(PlanRow(i, step.kind, step.label, step.rule(), step.params(),
                              p.t_min - t0_min, p.t_max - t0_max, t0_min, t0_max, p.soc_A, p.soc_B))
    if abs(p.charge) > recipe.setup.charge_balance_tolerance_C:
        p.warning(f"Sequence ends with {p.charge:+.2f} C net charge")
    return p


def format_plan(p: Plan) -> str:
    """Plain-text version of the Sequence tab (used by the CLI)."""
    def hm(s):
        return f"{int(s // 3600)}:{int(s % 3600 // 60):02d}"
    lines = [f"{'#':>3}  {'start':>11}  {'step':<26} {'how it ends':<62} {'SOC A/B after':>13}"]
    for r in p.rows:
        start = hm(r.start_min_s) if r.start_min_s == r.start_max_s else f"{hm(r.start_min_s)}–{hm(r.start_max_s)}"
        lines.append(f"{r.idx:>3}  {start:>11}  {r.label[:26]:<26} {r.rule[:62]:<62} "
                     f"{r.soc_A_after:.3f}/{r.soc_B_after:.3f}")
    lines.append(f"\nTotal: {hm(p.t_min)} to {hm(p.t_max)} (h:mm); final net charge {p.charge:+.2f} C")
    for w in p.warnings:
        lines.append(f"WARNING: {w}")
    for x in p.problems:
        lines.append(f"PROBLEM (blocks Start): {x}")
    return "\n".join(lines)
