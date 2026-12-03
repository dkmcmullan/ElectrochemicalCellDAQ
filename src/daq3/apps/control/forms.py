"""Recipe <-> editable parameter trees (pyqtgraph ParameterTree).

The Test setup tab edits WHAT ([run] [cell] [electrolyte] [setup]); the Sequence
tab edits WHEN ([sequence] [eis]). Both trees read from and write back to one
recipe dict, which is saved as TOML. Durations are shown in minutes and stored
in seconds. Keys the forms don't show (e.g. setup.template) are kept unchanged.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field

import tomli_w
from pyqtgraph.parametertree import Parameter


@dataclass(frozen=True)
class Field:
    path: tuple[str, ...]          # location in the recipe dict
    label: str
    kind: str                      # str | text | float | int | bool | choice | flows | minutes
    opts: dict = field(default_factory=dict)


def _eq(prefix: str, title: str) -> tuple[str, list[Field]]:
    p = ("sequence", prefix)
    return title, [Field(p + ("min_s",), "Minimum wait", "minutes"),
                   Field(p + ("timeout_s",), "Give up after", "minutes"),
                   Field(p + ("on_timeout",), "On timeout", "choice", {"limits": ["warn", "abort"]})]


SETUP_FORM: list[tuple[str, list[Field]]] = [
    ("Run", [Field(("run", "name"), "Run name", "str"),
             Field(("run", "notes"), "Notes", "text")]),
    ("Cell", [Field(("cell", "area_cm2"), "Active area", "float", {"suffix": " cm²", "step": 1}),
              Field(("cell", "current_sign_for_soc_increase"), "Current sign that raises SOC", "choice",
                    {"limits": [1, -1]})]),
    ("Electrolyte A (iron)", [
        Field(("electrolyte", "A", "concentration_M"), "Concentration", "float", {"suffix": " M", "step": 0.01, "decimals": 4}),
        Field(("electrolyte", "A", "volume_ml"), "Volume (tank + lines + cell)", "float", {"suffix": " mL", "step": 5}),
        Field(("electrolyte", "A", "n_e"), "Electrons per reaction", "int"),
        Field(("electrolyte", "A", "initial_soc"), "Initial SOC (fraction)", "float", {"step": 0.01, "decimals": 3})]),
    ("Electrolyte B (iodine)", [
        Field(("electrolyte", "B", "concentration_M"), "Concentration", "float", {"suffix": " M", "step": 0.01, "decimals": 4}),
        Field(("electrolyte", "B", "volume_ml"), "Volume (tank + lines + cell)", "float", {"suffix": " mL", "step": 5}),
        Field(("electrolyte", "B", "n_e"), "Electrons per reaction", "int"),
        Field(("electrolyte", "B", "initial_soc"), "Initial SOC (fraction)", "float", {"step": 0.01, "decimals": 3})]),
    ("Experiment", [
        Field(("setup", "flows_ml_min"), "Flows (mL/min, in order)", "flows"),
        Field(("setup", "cycles_per_flow"), "Cycles per flow", "int"),
        Field(("setup", "current_density_mA_cm2"), "Current density", "float", {"suffix": " mA/cm²", "step": 0.5, "decimals": 4}),
        Field(("setup", "first_soc_direction"), "First half-cycle SOC direction", "choice", {"limits": [-1, 1]}),
        Field(("setup", "charge_balance_tolerance_C"), "Charge-balance tolerance", "float", {"suffix": " C", "step": 0.1}),
        Field(("setup", "pre_pump_soak"), "Pump-off soak first", "bool"),
        Field(("setup", "pump_startup_observe"), "Observe pump startup", "bool"),
        Field(("setup", "eis"), "EIS", "choice", {"limits": ["off", "each_flow", "each_cycle"]})]),
]

SEQUENCE_FORM: list[tuple[str, list[Field]]] = [
    ("Pump-off soak", [Field(("sequence", "pre_pump_soak_s"), "Duration", "minutes"),
                       Field(("sequence", "pre_pump_baseline_s"), "Baseline from final", "minutes")]),
    ("Pump startup", [Field(("sequence", "pump_startup_observe_s"), "Observe for", "minutes")]),
    _eq("initial_equilibrate", "Initial equilibration"),
    _eq("subsequent_equilibrate", "Equilibration (later flows/cycles)"),
    ("Half-cycle", [Field(("sequence", "half_cycle_s"), "First-half duration", "minutes")]),
    _eq("inter_half_rest", "Rest between halves"),
    _eq("post_eis_recovery", "Recovery after EIS"),
    ("EIS", [Field(("eis", "ocv_min_s"), "OCV minimum wait", "minutes"),
             Field(("eis", "ocv_timeout_s"), "Skip EIS if OCV not stable after", "minutes"),
             Field(("eis", "f_high_Hz"), "Start frequency", "float", {"suffix": " Hz", "siPrefix": True}),
             Field(("eis", "f_low_Hz"), "End frequency", "float", {"suffix": " Hz", "siPrefix": True}),
             Field(("eis", "amplitude_mV"), "Amplitude", "float", {"suffix": " mV", "step": 1}),
             Field(("eis", "points_per_decade"), "Points per decade", "int")]),
    ("Final rest", [Field(("sequence", "final_rest_s"), "Duration", "minutes")]),
]


def _get(d: dict, path):
    for k in path:
        d = d[k]
    return d


def _set(d: dict, path, value):
    for k in path[:-1]:
        d = d.setdefault(k, {})
    d[path[-1]] = value


def _param(f: Field, value) -> dict:
    name = "/".join(f.path)
    base = {"name": name, "title": f.label}
    if f.kind == "minutes":
        return {**base, "type": "float", "value": float(value) / 60, "suffix": " min", "step": 1,
                "decimals": 5, "limits": (0, None)}
    if f.kind == "flows":
        return {**base, "type": "str", "value": ", ".join(f"{x:g}" for x in value)}
    if f.kind == "choice":
        return {**base, "type": "list", "value": value, **f.opts}
    if f.kind == "text":
        return {**base, "type": "text", "value": value}
    return {**base, "type": f.kind, "value": value, **f.opts}


def build_tree(form, recipe: dict) -> Parameter:
    children = []
    for title, fields in form:
        kids = []
        for f in fields:
            try:
                kids.append(_param(f, _get(recipe, f.path)))
            except KeyError:
                continue
        children.append({"name": title, "type": "group", "children": kids})
    return Parameter.create(name="form", type="group", children=children)


def read_tree(form, tree: Parameter, recipe: dict) -> dict:
    """Return a copy of `recipe` with every field the tree shows written back.
    Raises ValueError for text that isn't a valid flow list."""
    out = copy.deepcopy(recipe)
    for title, fields in form:
        group = tree.child(title)
        for f in fields:
            name = "/".join(f.path)
            if name not in [c.name() for c in group.children()]:
                continue
            v = group.child(name).value()
            if f.kind == "minutes":
                v = round(float(v) * 60, 3)
                v = int(v) if v == int(v) else v
            elif f.kind == "flows":
                try:
                    v = [float(x) for x in str(v).replace(";", ",").split(",") if x.strip()]
                except ValueError:
                    raise ValueError(f"Flows must be numbers separated by commas, got {group.child(name).value()!r}")
                v = [int(x) if x == int(x) else x for x in v]
            _set(out, f.path, v)
    return out


def to_toml(recipe: dict) -> str:
    return tomli_w.dumps(recipe)
