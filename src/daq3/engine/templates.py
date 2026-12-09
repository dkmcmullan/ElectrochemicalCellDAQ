"""Recipe -> list of steps. The experiment order lives here, as data."""
from __future__ import annotations

from daq3.core.config import Recipe, StationConfig
from daq3.engine.steps import ConstantCurrent, Eis, Equilibrate, Hold, Preflight, SetFlow, Step


def flow_sweep(r: Recipe, cfg: StationConfig) -> list[Step]:
    """The draft8 experiment, generalized to a sweep table: for each column (side A flow, side B flow,
    current density, optional half-cycle length), equilibrate, (EIS), first half, rest, charge-balanced return."""
    s, q = r.setup, r.sequence
    sign = s.first_soc_direction * r.current_sign_for_soc_increase
    steps: list[Step] = [Preflight(cfg.preflight_samples)]
    if s.pre_pump_soak:
        steps += [SetFlow(0, 0),
                  Hold(q.pre_pump_soak_s, "Pump-off soak", baseline_window_s=q.pre_pump_baseline_s)]
    for k, (flow_a, flow_b, density, own_half_s) in enumerate(s.sweep()):
        current = r.current_A(density) * sign
        half_s = own_half_s or q.half_cycle_s          # blank in the table = the Sequence tab's default
        label = f"Column {k + 1}: flow {flow_a:g}/{flow_b:g} mL/min, {density:g} mA/cm²"
        if own_half_s:
            label += f", half-cycle {half_s / 60:g} min"
        steps.append(SetFlow(flow_a, flow_b, label))
        if k == 0 and s.pump_startup_observe:
            steps.append(Hold(q.pump_startup_observe_s, "Pump startup"))
        for cycle in range(s.cycles_per_flow):
            first = k == 0 and cycle == 0
            steps.append(Equilibrate(q.initial_equilibrate if first else q.subsequent_equilibrate,
                                     "Initial equilibration" if first else "Equilibrate", capture_baseline=True))
            if cycle == 0 and s.eis != "off":
                steps += [Eis(r.eis),
                          Equilibrate(q.post_eis_recovery, "Post-EIS recovery", capture_baseline=True)]
            steps += [ConstantCurrent(current, "First half", duration_s=half_s,
                                      tolerance_C=s.charge_balance_tolerance_C),
                      Equilibrate(q.inter_half_rest, "Inter-half rest", capture_baseline=False),
                      ConstantCurrent(-current, "Return", return_to_charge_C=0.0,
                                      tolerance_C=s.charge_balance_tolerance_C)]
            if s.eis == "each_cycle":
                steps.append(Eis(r.eis, "EIS after cycle"))
    if q.final_rest_s > 0:
        steps.append(Hold(q.final_rest_s, "Final rest"))
    return steps


TEMPLATES = {"flow_sweep": flow_sweep}


def build_steps(r: Recipe, cfg: StationConfig) -> list[Step]:
    return TEMPLATES[r.setup.template](r, cfg)
