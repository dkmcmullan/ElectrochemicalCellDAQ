"""Recipe <-> editable parameter trees (pyqtgraph ParameterTree).

The Test setup tab edits WHAT ([run] [cell] [electrolyte] [setup], with the flows and
current densities in a sweep table, see sweep_from_recipe/sweep_to_recipe); the Sequence
tab edits WHEN ([sequence] [eis]). Both trees read from and write back to one
recipe dict, which is saved as TOML. Durations are shown in minutes and stored
in seconds. Keys the forms don't show (e.g. setup.template) are kept unchanged.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field

from pyqtgraph.parametertree import Parameter

from daq3.core.config import update_toml


@dataclass(frozen=True)
class Field:
    path: tuple[str, ...]          # location in the recipe dict
    label: str
    kind: str                      # str | text | float | int | bool | choice | flows | minutes | strlist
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
        # Flows and current density are edited in the sweep table below the tree (SweepTable).
        Field(("setup", "cycles_per_flow"), "Cycles per column", "int"),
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
    ("Half-cycle", [Field(("sequence", "half_cycle_s"), "First-half duration (default for blank sweep cells)",
                           "minutes")]),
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


def _lim(path, label, unit, **opts):
    return Field(("limits",) + (path,), label, "float", {"suffix": f" {unit}" if unit else "", **opts})


STATION_FORM: list[tuple[str, list[Field]]] = [
    ("Instruments", [Field(("instruments", "agilent"), "Agilent 34972A VISA address", "str"),
                     Field(("instruments", "visa_backend"), "VISA backend", "str"),
                     Field(("instruments", "vsp300_address"), "VSP-300 address", "str"),
                     Field(("instruments", "vsp300_channel"), "VSP-300 channel", "int"),
                     Field(("instruments", "booster"), "Booster attached", "bool"),
                     Field(("instruments", "potentiostat"), "Potentiostat", "choice", {"limits": ["vsp300", "none"]}),
                     Field(("instruments", "vsp300_sdk_path"), "EC-Lab Development Package folder", "str"),
                     Field(("instruments", "vsp300_i_range"), "VSP-300 current range", "choice",
                           {"limits": ["booster", "1A", "100mA", "10mA"]}),
                     Field(("instruments", "vsp300_bandwidth"), "VSP-300 bandwidth (1 slow .. 9 fast)", "int"),
                     Field(("instruments", "vsp300_record_dt_s"), "VSP-300 record interval", "float",
                           {"suffix": " s"})]),
    ("Agilent channels (slot*100 + channel; thermistor sense = channel + 10)", [
        Field(("agilent_channels", "slot"), "Slot", "int"),
        Field(("agilent_channels", "cell_voltage"), "Cell voltage", "int"),
        Field(("agilent_channels", "nplc"), "Integration time (NPLC)", "float"),
        *[Field(("agilent_channels", "thermistors", n), n.replace("_", " "), "int")
          for n in ("sideA_inlet", "sideA_outlet", "sideB_inlet", "sideB_outlet", "ambient", "sideA_tank",
                    "sideB_tank")]]),
    ("Calibration files (relative to station.toml)", [
        Field(("calibration", "thermistors"), "Thermistors", "str"),
        Field(("calibration", "pumps"), "Pumps", "str")]),
    ("Pumps", [Field(("pumps", "channels"), "Output channels [A, B]", "strlist"),
               Field(("pumps", "full_scale_ml_min"), "Full scale", "float", {"suffix": " mL/min"}),
               Field(("pumps", "min_ml_min"), "Published minimum", "float", {"suffix": " mL/min"}),
               Field(("pumps", "stop_mA"), "Stop current", "float", {"suffix": " mA"}),
               Field(("pumps", "max_mA"), "Maximum current", "float", {"suffix": " mA"})]),
    ("Safety limits", [_lim("max_current_A", "Maximum current", "A"),
                       _lim("cell_voltage_min_V", "Cell voltage min (hardware limit)", "V", decimals=4),
                       _lim("cell_voltage_max_V", "Cell voltage max (hardware limit)", "V", decimals=4),
                       _lim("temperature_min_C", "Temperature min", "°C"),
                       _lim("temperature_max_C", "Temperature max", "°C"),
                       _lim("soc_min", "SOC min", "", decimals=3), _lim("soc_max", "SOC max", "", decimals=3),
                       _lim("voltage_agreement_V", "VSP vs Agilent warning", "V", decimals=4),
                       _lim("current_tracking_frac", "Current tracking tolerance (fraction)", "", decimals=3),
                       _lim("current_tracking_abs_A", "Current tracking tolerance (absolute)", "A", decimals=4),
                       _lim("current_tracking_grace_s", "Current tracking grace", "s"),
                       _lim("max_sample_gap_s", "Max gap between scans", "s")]),
    ("Acquisition", [Field(("acquisition", "sample_interval_s"), "Scan interval", "float", {"suffix": " s"}),
                     Field(("acquisition", "preflight_samples"), "Preflight scans", "int")]),
    ("Thermal stability (equilibrium test)", [
        Field(("stability", "window_s"), "Window", "float", {"suffix": " s"}),
        Field(("stability", "hold_s"), "Hold", "float", {"suffix": " s"}),
        Field(("stability", "slope_K_min"), "Max slope", "float", {"suffix": " K/min", "decimals": 5}),
        Field(("stability", "noise_K"), "Max noise", "float", {"suffix": " K", "decimals": 5})]),
    ("OCV stability (before EIS)", [
        Field(("ocv_stability", "window_s"), "Window", "float", {"suffix": " s"}),
        Field(("ocv_stability", "hold_s"), "Hold", "float", {"suffix": " s"}),
        Field(("ocv_stability", "slope_V_min"), "Max slope", "float", {"suffix": " V/min", "decimals": 6}),
        Field(("ocv_stability", "noise_V"), "Max noise", "float", {"suffix": " V", "decimals": 6})]),
    ("Data storage", [Field(("store", "synchronous"), "SQLite sync", "choice", {"limits": ["FULL", "NORMAL"]})]),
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
    if f.kind == "strlist":
        return {**base, "type": "str", "value": ", ".join(value)}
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
            elif f.kind == "strlist":
                v = [x.strip() for x in str(v).split(",") if x.strip()]
            _set(out, f.path, v)
    return out


SWEEP_ROWS = (("flows_ml_min", "Side A flow (mL/min)"), ("flows_B_ml_min", "Side B flow (mL/min)"),
              ("current_density_mA_cm2", "Current density (mA/cm²)"),
              ("half_cycles_s", "Half-cycle length (min, blank = default)"))
OPTIONAL_ROW = 3          # the half-cycle row: blank cells mean "use the Sequence tab's default"


def sweep_from_recipe(recipe: dict) -> list[list[float | None]]:
    """The sweep table's rows from a recipe: [side A flows], [side B flows], [current densities],
    [half-cycle minutes or None]. An empty side B list means "same as A"; a single current density
    applies to every column; a half-cycle of 0 (or no list) means the Sequence tab's default."""
    s = recipe.get("setup", {})
    a = list(s.get("flows_ml_min") or [])
    b = list(s.get("flows_B_ml_min") or a)
    j = s.get("current_density_mA_cm2", [])
    j = [j] * len(a) if isinstance(j, (int, float)) else list(j)
    h = list(s.get("half_cycles_s") or [0] * len(a))
    return [a, b, j, [x / 60 if x else None for x in h]]


def _clean(x: float):
    return int(x) if x == int(x) else x


def sweep_to_recipe(rows: list[list[str]], recipe: dict) -> dict:
    """Write the table's text cells (four rows, one column per step) into a copy of `recipe`.
    Raises ValueError, naming the cell, for anything that isn't a positive number."""
    out = copy.deepcopy(recipe)
    values = []
    for r, ((key, label), cells) in enumerate(zip(SWEEP_ROWS, rows)):
        row = []
        for c, text in enumerate(cells, start=1):
            if r == OPTIONAL_ROW and not str(text).strip():
                row.append(0)
                continue
            try:
                v = float(str(text).strip())
            except ValueError:
                raise ValueError(f"Sweep table, {label}, column {c}: {text!r} is not a number") from None
            if not v > 0:
                raise ValueError(f"Sweep table, {label}, column {c}: must be greater than 0")
            row.append(_clean(v))
        values.append(row)
    if not values[0]:
        raise ValueError("Sweep table: add at least one column")
    s = out.setdefault("setup", {})
    s["flows_ml_min"], s["flows_B_ml_min"], s["current_density_mA_cm2"] = values[:3]
    halves = [_clean(round(m * 60, 3)) for m in values[3]]           # minutes in the table, seconds in the file
    if any(halves) or s.get("half_cycles_s"):
        s["half_cycles_s"] = halves
    return out


def to_toml(recipe: dict, original_text: str) -> str:
    """The edited recipe as TOML, keeping the original file's comments and layout."""
    return update_toml(original_text, recipe)
