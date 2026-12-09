"""Station and recipe settings: TOML files -> frozen dataclasses.

Two files, two jobs:
  station.toml  - the bench (addresses, channel map, limits, method defaults).
                  Edited on the Admin tab. Changes only when hardware changes.
  recipe .toml  - one experiment. [setup] = WHAT (Test setup tab),
                  [sequence] + [eis] = WHEN (Sequence tab).

Everything is frozen: once loaded, nothing downstream can change a setting
mid-run. Checks here cover single values (types, ranges). Checks that need
the whole experiment (SOC trajectory, total charge) live in engine/planning.py.
"""
from __future__ import annotations

import hashlib
import tomllib

import tomlkit
from dataclasses import dataclass, fields
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

THERMISTOR_NAMES = ("sideA_inlet", "sideA_outlet", "sideB_inlet", "sideB_outlet",
                    "ambient", "sideA_tank", "sideB_tank")
EIS_MODES = ("off", "each_flow", "each_cycle")
POTENTIOSTATS = ("vsp300", "none")
EXTRA_KINDS = ("RES", "FRES", "VDC")          # 2-wire ohms, 4-wire ohms, DC volts
VSP_I_RANGES = ("booster", "1A", "100mA", "10mA")      # auto-range isn't allowed in CP
TIMEOUT_ACTIONS = ("warn", "abort")
NON_BOOSTER_MAX_A = 0.5     # without the booster's range, refuse any current command above this


class ConfigError(ValueError):
    """A setting is missing, the wrong type, or out of range."""


def current_range_problem(i_range: str, current_A: float) -> str | None:
    """Why a current command can't run on this VSP-300 I range, or None if it can.

    Only the booster range may command more than 500 mA; every other range
    (1A, 100mA, 10mA) refuses it before anything reaches the instrument.
    """
    if i_range != "booster" and abs(current_A) > NON_BOOSTER_MAX_A:
        return (f"{abs(current_A) * 1000:.4g} mA is over {NON_BOOSTER_MAX_A * 1000:g} mA, which needs the VSP-300 "
                f"I range \"booster\" (station I range is \"{i_range}\")")
    return None


# --------------------------------------------------------------------------- helpers

def _table(d: Mapping, key: str, where: str) -> Mapping:
    if key not in d or not isinstance(d[key], dict):
        raise ConfigError(f"{where}: missing [{key}] table")
    return d[key]


def _num(d: Mapping, key: str, where: str, *, lo=None, hi=None, positive=False,
         integer=False, default=None) -> float | int:
    if key not in d:
        if default is not None:
            return default
        raise ConfigError(f"{where}: missing '{key}'")
    v = d[key]
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ConfigError(f"{where}.{key}: expected a number, got {v!r}")
    if integer and int(v) != v:
        raise ConfigError(f"{where}.{key}: expected an integer, got {v!r}")
    if positive and not v > 0:
        raise ConfigError(f"{where}.{key}: must be > 0, got {v!r}")
    if lo is not None and v < lo:
        raise ConfigError(f"{where}.{key}: must be >= {lo}, got {v!r}")
    if hi is not None and v > hi:
        raise ConfigError(f"{where}.{key}: must be <= {hi}, got {v!r}")
    return int(v) if integer else float(v)


def _str(d: Mapping, key: str, where: str, *, choices=None, default=None) -> str:
    if key not in d:
        if default is not None:
            return default
        raise ConfigError(f"{where}: missing '{key}'")
    v = d[key]
    if not isinstance(v, str):
        raise ConfigError(f"{where}.{key}: expected text, got {v!r}")
    if choices and v not in choices:
        raise ConfigError(f"{where}.{key}: must be one of {choices}, got {v!r}")
    return v


def _bool(d: Mapping, key: str, where: str) -> bool:
    if not isinstance(d.get(key), bool):
        raise ConfigError(f"{where}.{key}: expected true/false")
    return d[key]


# --------------------------------------------------------------------------- station

@dataclass(frozen=True)
class Instruments:
    visa_backend: str
    agilent: str
    vsp300_address: str
    vsp300_channel: int
    booster: bool
    pump_channels: tuple[str, str]
    potentiostat: str = "vsp300"            # "none" = run without one (temperatures + pumps only)
    vsp300_sdk_path: str = r"C:\EC-Lab Development Package"
    vsp300_i_range: str = "booster"
    vsp300_record_dt_s: float = 1.0
    vsp300_bandwidth: int = 3               # 1 (slowest) .. 9 (fastest); 3 is the fastest stable with the booster (2026-12-07)


@dataclass(frozen=True)
class ExtraChannel:
    """A logged-only Agilent channel (e.g. a water-jacket thermistor). Never used for safety."""
    name: str
    channel: int                        # full channel number, e.g. 301
    kind: str                           # RES | FRES | VDC


@dataclass(frozen=True)
class AgilentChannels:
    slot: int
    thermistors: Mapping[str, int]      # name -> local channel (1..10); sense = local + 10
    cell_voltage: int
    nplc: float = 1.0
    extra: tuple[ExtraChannel, ...] = ()

    def channel(self, local: int) -> int:
        return self.slot * 100 + local


@dataclass(frozen=True)
class PumpSettings:
    full_scale_ml_min: float
    min_ml_min: float
    stop_mA: float
    max_mA: float


@dataclass(frozen=True)
class Limits:
    max_current_A: float
    cell_voltage_min_V: float
    cell_voltage_max_V: float
    temperature_min_C: float
    temperature_max_C: float
    soc_min: float
    soc_max: float
    voltage_agreement_V: float
    current_tracking_frac: float
    current_tracking_abs_A: float
    current_tracking_grace_s: float
    max_sample_gap_s: float


@dataclass(frozen=True)
class Stability:
    """Thermal-equilibrium criteria (method defaults)."""
    window_s: float
    hold_s: float
    slope_K_min: float
    noise_K: float


@dataclass(frozen=True)
class OcvStability:
    """Cell-voltage stability required before an EIS sweep."""
    window_s: float
    hold_s: float
    slope_V_min: float
    noise_V: float


@dataclass(frozen=True)
class StationConfig:
    instruments: Instruments
    agilent: AgilentChannels
    thermistor_calibration: Path
    pump_calibration: Path
    pumps: PumpSettings
    limits: Limits
    sample_interval_s: float
    preflight_samples: int
    stability: Stability
    ocv_stability: OcvStability
    db_synchronous: str
    source_text: str
    source_sha256: str


def load_station(path: str | Path) -> StationConfig:
    path = Path(path)
    return parse_station(path.read_bytes().decode("utf-8"), path.name, path.parent)


def parse_station(text: str, name: str = "station.toml", base_dir: Path | None = None) -> StationConfig:
    """Station settings from TOML text. Calibration paths are relative to base_dir."""
    try:
        d = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{name}: {e}") from e
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    path = Path(base_dir or ".") / name
    w = name
    ins = _table(d, "instruments", w)
    ch = _table(d, "agilent_channels", w)
    cal = _table(d, "calibration", w)
    pumps = _table(d, "pumps", w)
    lim = _table(d, "limits", w)
    acq = _table(d, "acquisition", w)
    st = _table(d, "stability", w)
    ocv = _table(d, "ocv_stability", w)
    store = d.get("store", {})

    therm = ch.get("thermistors")
    if not isinstance(therm, dict) or set(therm) != set(THERMISTOR_NAMES):
        raise ConfigError(f"{w}.agilent_channels.thermistors: need exactly {THERMISTOR_NAMES}")
    locals_ = [_num(therm, n, f"{w}.thermistors", lo=1, hi=10, integer=True) for n in THERMISTOR_NAMES]
    v_ch = _num(ch, "cell_voltage", f"{w}.agilent_channels", lo=1, hi=20, integer=True)
    used = locals_ + [x + 10 for x in locals_] + [v_ch]
    if len(set(used)) != len(used):
        raise ConfigError(f"{w}: duplicate Agilent channels (thermistor sense = channel + 10)")

    extras = []
    slot_ = _num(ch, "slot", f"{w}.agilent_channels", lo=1, hi=3, integer=True)
    full_used = {slot_ * 100 + x for x in used}
    ex = ch.get("extra", {})
    if not isinstance(ex, dict):
        raise ConfigError(f"{w}.agilent_channels.extra: expected a table of name = {{ channel = 301, kind = \"RES\" }}")
    for nm, spec in ex.items():
        wx = f"{w}.agilent_channels.extra.{nm}"
        if not nm.isidentifier() or nm in THERMISTOR_NAMES:
            raise ConfigError(f"{wx}: name must be a plain identifier and not a main thermistor name")
        if not isinstance(spec, dict):
            raise ConfigError(f"{wx}: expected {{ channel = 301, kind = \"RES\" }}")
        c = _num(spec, "channel", wx, lo=101, hi=399, integer=True)
        kind = _str(spec, "kind", wx, choices=EXTRA_KINDS)
        need = [c, c + 10] if kind == "FRES" else [c]
        if any(x in full_used for x in need):
            raise ConfigError(f"{wx}: channel {c} is already in use")
        full_used.update(need)
        extras.append(ExtraChannel(nm, c, kind))

    pump_ch = pumps.get("channels")
    if not (isinstance(pump_ch, list) and len(pump_ch) == 2 and len(set(pump_ch)) == 2):
        raise ConfigError(f"{w}.pumps.channels: need two distinct channel names [A, B]")

    limits = Limits(
        max_current_A=_num(lim, "max_current_A", w, positive=True),
        cell_voltage_min_V=_num(lim, "cell_voltage_min_V", w),
        cell_voltage_max_V=_num(lim, "cell_voltage_max_V", w),
        temperature_min_C=_num(lim, "temperature_min_C", w),
        temperature_max_C=_num(lim, "temperature_max_C", w),
        soc_min=_num(lim, "soc_min", w, lo=0, hi=1),
        soc_max=_num(lim, "soc_max", w, lo=0, hi=1),
        voltage_agreement_V=_num(lim, "voltage_agreement_V", w, positive=True),
        current_tracking_frac=_num(lim, "current_tracking_frac", w, positive=True),
        current_tracking_abs_A=_num(lim, "current_tracking_abs_A", w, positive=True),
        current_tracking_grace_s=_num(lim, "current_tracking_grace_s", w, lo=0),
        max_sample_gap_s=_num(lim, "max_sample_gap_s", w, positive=True),
    )
    if not limits.cell_voltage_min_V < limits.cell_voltage_max_V:
        raise ConfigError(f"{w}.limits: cell_voltage_min_V must be < cell_voltage_max_V")
    if not limits.temperature_min_C < limits.temperature_max_C:
        raise ConfigError(f"{w}.limits: temperature_min_C must be < temperature_max_C")
    if not limits.soc_min < limits.soc_max:
        raise ConfigError(f"{w}.limits: soc_min must be < soc_max")

    sample = _num(acq, "sample_interval_s", w, positive=True)
    if limits.max_sample_gap_s < sample:
        raise ConfigError(f"{w}: max_sample_gap_s must be >= sample_interval_s")

    return StationConfig(
        instruments=Instruments(
            visa_backend=_str(ins, "visa_backend", w),
            agilent=_str(ins, "agilent", w),
            vsp300_address=_str(ins, "vsp300_address", w),
            vsp300_channel=_num(ins, "vsp300_channel", w, lo=1, integer=True),
            booster=_bool(ins, "booster", w),
            pump_channels=(pump_ch[0], pump_ch[1]),
            potentiostat=_str(ins, "potentiostat", w, choices=POTENTIOSTATS, default="vsp300"),
            vsp300_sdk_path=_str(ins, "vsp300_sdk_path", w, default=r"C:\EC-Lab Development Package"),
            vsp300_i_range=_str(ins, "vsp300_i_range", w, choices=VSP_I_RANGES, default="booster"),
            vsp300_record_dt_s=_num(ins, "vsp300_record_dt_s", w, positive=True, default=1.0),
            vsp300_bandwidth=_num(ins, "vsp300_bandwidth", w, lo=1, hi=9, integer=True, default=3),
        ),
        agilent=AgilentChannels(
            slot=_num(ch, "slot", w, lo=1, hi=3, integer=True),
            thermistors=MappingProxyType(dict(zip(THERMISTOR_NAMES, locals_))),
            cell_voltage=v_ch,
            nplc=_num(ch, "nplc", f"{w}.agilent_channels", lo=0.02, hi=200, default=1.0),
            extra=tuple(extras),
        ),
        thermistor_calibration=(path.parent / _str(cal, "thermistors", w)).resolve(),
        pump_calibration=(path.parent / _str(cal, "pumps", w)).resolve(),
        pumps=PumpSettings(
            full_scale_ml_min=_num(pumps, "full_scale_ml_min", w, positive=True),
            min_ml_min=_num(pumps, "min_ml_min", w, lo=0),
            stop_mA=_num(pumps, "stop_mA", w, lo=0, hi=4),
            max_mA=_num(pumps, "max_mA", w, lo=4, hi=20),
        ),
        limits=limits,
        sample_interval_s=sample,
        preflight_samples=_num(acq, "preflight_samples", w, lo=3, integer=True),
        stability=Stability(
            window_s=_num(st, "window_s", w, positive=True),
            hold_s=_num(st, "hold_s", w, lo=0),
            slope_K_min=_num(st, "slope_K_min", w, positive=True),
            noise_K=_num(st, "noise_K", w, positive=True),
        ),
        ocv_stability=OcvStability(
            window_s=_num(ocv, "window_s", w, positive=True),
            hold_s=_num(ocv, "hold_s", w, lo=0),
            slope_V_min=_num(ocv, "slope_V_min", w, positive=True),
            noise_V=_num(ocv, "noise_V", w, positive=True),
        ),
        db_synchronous=_str(store, "synchronous", w, choices=("FULL", "NORMAL"), default="FULL"),
        source_text=text,
        source_sha256=sha,
    )


# --------------------------------------------------------------------------- recipe

@dataclass(frozen=True)
class Electrolyte:
    concentration_M: float
    volume_ml: float
    n_e: int
    initial_soc: float


@dataclass(frozen=True)
class Setup:
    """WHAT the experiment is (Test setup tab).

    The sweep is a table with one column per step: side A flow, side B flow and
    current density. Columns run left to right.
    """
    template: str
    flows_ml_min: tuple[float, ...]            # side A (pump A), one entry per step
    cycles_per_flow: int
    current_densities_mA_cm2: tuple[float, ...]   # one per step (a single number in the file = same for all)
    first_soc_direction: int
    charge_balance_tolerance_C: float
    pre_pump_soak: bool
    pump_startup_observe: bool
    eis: str
    flows_B_ml_min: tuple[float, ...] = ()     # side B (pump B); empty = same as side A
    half_cycles_s: tuple[float | None, ...] = ()   # per step; None (0 in the file) = sequence.half_cycle_s

    def flow_pairs(self) -> tuple[tuple[float, float], ...]:
        """(A, B) flow for each flow step."""
        return tuple(zip(self.flows_ml_min, self.flows_B_ml_min or self.flows_ml_min))

    def sweep(self) -> tuple[tuple[float, float, float, float | None], ...]:
        """(side A flow, side B flow, current density mA/cm², half-cycle s or None for the Sequence
        tab's default) for each step, in run order."""
        halves = self.half_cycles_s or (None,) * len(self.flows_ml_min)
        return tuple((a, b, j, h) for (a, b), j, h in zip(self.flow_pairs(), self.current_densities_mA_cm2, halves))


@dataclass(frozen=True)
class EquilibrateTiming:
    min_s: float
    timeout_s: float
    on_timeout: str


@dataclass(frozen=True)
class Sequence:
    """WHEN things happen (Sequence tab)."""
    pre_pump_soak_s: float
    pre_pump_baseline_s: float
    pump_startup_observe_s: float
    half_cycle_s: float
    initial_equilibrate: EquilibrateTiming
    subsequent_equilibrate: EquilibrateTiming
    post_eis_recovery: EquilibrateTiming
    inter_half_rest: EquilibrateTiming
    final_rest_s: float


@dataclass(frozen=True)
class EisSettings:
    ocv_min_s: float
    ocv_timeout_s: float
    f_high_Hz: float
    f_low_Hz: float
    amplitude_mV: float
    points_per_decade: int


@dataclass(frozen=True)
class Recipe:
    name: str
    notes: str
    area_cm2: float
    current_sign_for_soc_increase: int
    side_A: Electrolyte
    side_B: Electrolyte
    setup: Setup
    sequence: Sequence
    eis: EisSettings
    source_text: str
    source_sha256: str

    def current_A(self, density_mA_cm2: float) -> float:
        """Magnitude of the half-cycle current for a current density."""
        return density_mA_cm2 / 1000 * self.area_cm2


def _electrolyte(d: Mapping, where: str) -> Electrolyte:
    return Electrolyte(
        concentration_M=_num(d, "concentration_M", where, positive=True),
        volume_ml=_num(d, "volume_ml", where, positive=True),
        n_e=_num(d, "n_e", where, lo=1, integer=True),
        initial_soc=_num(d, "initial_soc", where, lo=0, hi=1),
    )


def _eq(d: Mapping, key: str, where: str) -> EquilibrateTiming:
    t = _table(d, key, where)
    w = f"{where}.{key}"
    e = EquilibrateTiming(
        min_s=_num(t, "min_s", w, lo=0),
        timeout_s=_num(t, "timeout_s", w, positive=True),
        on_timeout=_str(t, "on_timeout", w, choices=TIMEOUT_ACTIONS),
    )
    if e.timeout_s <= e.min_s:
        raise ConfigError(f"{w}: timeout_s must exceed min_s")
    return e


def _sign(d: Mapping, key: str, where: str) -> int:
    v = d.get(key)
    if v not in (-1, 1) or isinstance(v, bool):
        raise ConfigError(f"{where}.{key}: must be -1 or +1")
    return int(v)


def load_recipe(path: str | Path) -> Recipe:
    path = Path(path)
    return parse_recipe(path.read_bytes().decode("utf-8"), path.name)


def parse_recipe(text: str, name: str = "recipe") -> Recipe:
    """Recipe from TOML text (the GUI previews and starts runs from unsaved edits this way)."""
    try:
        d = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{name}: {e}") from e
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    w = name
    run = _table(d, "run", w)
    cell = _table(d, "cell", w)
    el = _table(d, "electrolyte", w)
    s = _table(d, "setup", w)
    q = _table(d, "sequence", w)
    e = _table(d, "eis", w)

    flows = s.get("flows_ml_min")
    if not (isinstance(flows, list) and flows
            and all(isinstance(f, (int, float)) and not isinstance(f, bool) and f > 0 for f in flows)):
        raise ConfigError(f"{w}.setup.flows_ml_min: need a list of positive flows")
    flows_B = s.get("flows_B_ml_min", [])
    if not (isinstance(flows_B, list)
            and all(isinstance(f, (int, float)) and not isinstance(f, bool) and f > 0 for f in flows_B)):
        raise ConfigError(f"{w}.setup.flows_B_ml_min: need a list of positive flows (or [] for same as side A)")
    if flows_B and len(flows_B) != len(flows):
        raise ConfigError(f"{w}.setup.flows_B_ml_min: has {len(flows_B)} entries but flows_ml_min has "
                          f"{len(flows)}; give one side-B flow per step, or [] for same as side A")
    dens = s.get("current_density_mA_cm2")
    if isinstance(dens, (int, float)) and not isinstance(dens, bool):
        dens = [_num(s, "current_density_mA_cm2", f"{w}.setup", positive=True)] * len(flows)
    elif not (isinstance(dens, list) and dens
              and all(isinstance(x, (int, float)) and not isinstance(x, bool) and x > 0 for x in dens)):
        raise ConfigError(f"{w}.setup.current_density_mA_cm2: need a positive number, or a list with one "
                          f"positive current density per step")
    elif len(dens) != len(flows):
        raise ConfigError(f"{w}.setup.current_density_mA_cm2: has {len(dens)} entries but flows_ml_min has "
                          f"{len(flows)}; give one current density per step")
    halves = s.get("half_cycles_s", [])
    if not (isinstance(halves, list)
            and all(isinstance(x, (int, float)) and not isinstance(x, bool) and x >= 0 for x in halves)):
        raise ConfigError(f"{w}.setup.half_cycles_s: need a list of durations in seconds, 0 = the sequence "
                          f"default (or [] for the default everywhere)")
    if halves and len(halves) != len(flows):
        raise ConfigError(f"{w}.setup.half_cycles_s: has {len(halves)} entries but flows_ml_min has "
                          f"{len(flows)}; give one per step (0 = default), or []")
    name = _str(run, "name", w).strip()
    if not name:
        raise ConfigError(f"{w}.run.name: must not be empty")

    eis = EisSettings(
        ocv_min_s=_num(e, "ocv_min_s", f"{w}.eis", lo=0),
        ocv_timeout_s=_num(e, "ocv_timeout_s", f"{w}.eis", positive=True),
        f_high_Hz=_num(e, "f_high_Hz", f"{w}.eis", positive=True),
        f_low_Hz=_num(e, "f_low_Hz", f"{w}.eis", positive=True),
        amplitude_mV=_num(e, "amplitude_mV", f"{w}.eis", positive=True, hi=50),
        points_per_decade=_num(e, "points_per_decade", f"{w}.eis", lo=1, integer=True),
    )
    if eis.f_low_Hz >= eis.f_high_Hz:
        raise ConfigError(f"{w}.eis: f_low_Hz must be < f_high_Hz")

    sequence = Sequence(
        pre_pump_soak_s=_num(q, "pre_pump_soak_s", f"{w}.sequence", positive=True),
        pre_pump_baseline_s=_num(q, "pre_pump_baseline_s", f"{w}.sequence", positive=True),
        pump_startup_observe_s=_num(q, "pump_startup_observe_s", f"{w}.sequence", positive=True),
        half_cycle_s=_num(q, "half_cycle_s", f"{w}.sequence", positive=True),
        initial_equilibrate=_eq(q, "initial_equilibrate", f"{w}.sequence"),
        subsequent_equilibrate=_eq(q, "subsequent_equilibrate", f"{w}.sequence"),
        post_eis_recovery=_eq(q, "post_eis_recovery", f"{w}.sequence"),
        inter_half_rest=_eq(q, "inter_half_rest", f"{w}.sequence"),
        final_rest_s=_num(q, "final_rest_s", f"{w}.sequence", lo=0),
    )
    if sequence.pre_pump_baseline_s > sequence.pre_pump_soak_s:
        raise ConfigError(f"{w}.sequence: pre_pump_baseline_s must fit inside pre_pump_soak_s")

    return Recipe(
        name=name,
        notes=_str(run, "notes", w, default=""),
        area_cm2=_num(cell, "area_cm2", f"{w}.cell", positive=True),
        current_sign_for_soc_increase=_sign(cell, "current_sign_for_soc_increase", f"{w}.cell"),
        side_A=_electrolyte(_table(el, "A", f"{w}.electrolyte"), f"{w}.electrolyte.A"),
        side_B=_electrolyte(_table(el, "B", f"{w}.electrolyte"), f"{w}.electrolyte.B"),
        setup=Setup(
            template=_str(s, "template", f"{w}.setup", choices=("flow_sweep",)),
            flows_ml_min=tuple(float(f) for f in flows),
            flows_B_ml_min=tuple(float(f) for f in flows_B),
            cycles_per_flow=_num(s, "cycles_per_flow", f"{w}.setup", lo=1, integer=True),
            current_densities_mA_cm2=tuple(float(x) for x in dens),
            half_cycles_s=tuple(float(x) if x > 0 else None for x in halves),
            first_soc_direction=_sign(s, "first_soc_direction", f"{w}.setup"),
            charge_balance_tolerance_C=_num(s, "charge_balance_tolerance_C", f"{w}.setup", positive=True),
            pre_pump_soak=_bool(s, "pre_pump_soak", f"{w}.setup"),
            pump_startup_observe=_bool(s, "pump_startup_observe", f"{w}.setup"),
            eis=_str(s, "eis", f"{w}.setup", choices=EIS_MODES),
        ),
        sequence=sequence,
        eis=eis,
        source_text=text,
        source_sha256=sha,
    )


def as_dict(obj: Any) -> Any:
    """Dataclass -> plain dict (for JSON / display). Skips the raw source text."""
    if hasattr(obj, "__dataclass_fields__"):
        return {f.name: as_dict(getattr(obj, f.name)) for f in fields(obj)
                if f.name not in ("source_text",)}
    if isinstance(obj, Mapping):
        return {k: as_dict(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [as_dict(v) for v in obj]
    if isinstance(obj, Path):
        return str(obj)
    return obj


def update_toml(original_text: str, values: Mapping) -> str:
    """Write `values` into the original TOML text, keeping its comments and layout.

    Keys present in `values` are set (nested tables are updated key by key);
    keys only in the original are left alone.
    """
    doc = tomlkit.parse(original_text)

    def merge(target, new):
        for k, v in new.items():
            if isinstance(v, Mapping) and k in target and hasattr(target[k], "items"):
                merge(target[k], v)
            elif k not in target or target[k] != v:
                target[k] = v
    merge(doc, values)
    return tomlkit.dumps(doc)
