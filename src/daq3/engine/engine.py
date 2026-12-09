"""Running an experiment: one function that does a whole run, and a thread that GUIs talk to.

    execute_run(...)  load -> plan -> new run folder -> connect -> steps -> outputs off -> close.
                      Always ends with current and pumps off, whatever happened.
    Engine            a thread with a command queue: StartRun, Abort, Note, Quit.
"""
from __future__ import annotations

import math
import queue
import re
import threading
import traceback
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from daq3 import __version__
from daq3.core.clock import FakeClock, RealClock
from daq3.core.config import (StationConfig, as_dict, current_range_problem, load_recipe, load_station,
                              parse_recipe)
from daq3.core.pumps import load_pump_calibration
from daq3.core.thermistor import load_extra_calibrations, load_thermistor_calibration
from daq3.core.electrochem import soc
from daq3.drivers.null import NoPotentiostat
from daq3.engine.context import Abort, AbortRequested, EndManual, Fault, ManualAction, Note, RunContext
from daq3.engine.planning import plan
from daq3.engine.station import Station
from daq3.engine.steps import ConstantCurrent, Eis, SetFlow, SetPumpCurrent
from daq3.engine.templates import build_steps
from daq3.store.writer import RunStore

__all__ = ["Engine", "StartRun", "StartManual", "Abort", "Note", "ManualAction", "EndManual", "Quit",
           "execute_run", "execute_manual", "load_everything", "make_instruments"]


@dataclass(frozen=True)
class StartRun:
    station_path: Path
    recipe_path: Path | None
    runs_dir: Path
    fake: bool = False
    speed: float = 100.0
    recipe_text: str | None = None      # GUI: run the edited recipe without saving it first


@dataclass(frozen=True)
class Quit:
    pass


def load_everything(station_path, recipe_path=None, recipe_text: str | None = None):
    """Station, recipe, calibrations, steps and plan. Nothing touches hardware.

    Give recipe_path, or recipe_text (TOML) for an unsaved recipe from the GUI.
    """
    cfg = load_station(station_path)
    recipe = parse_recipe(recipe_text, "edited recipe") if recipe_text is not None else load_recipe(recipe_path)
    thermistors, therm_sha = load_thermistor_calibration(cfg.thermistor_calibration, cfg.agilent.slot,
                                                         cfg.agilent.thermistors)
    pump_curves, pump_sha = load_pump_calibration(cfg.pump_calibration)
    steps = build_steps(recipe, cfg)
    p = plan(steps, cfg, recipe, pump_curves)
    return cfg, recipe, thermistors, therm_sha, pump_curves, pump_sha, steps, p


def make_instruments(cfg: StationConfig, thermistors, pump_curves, clock, fake: bool, seed: int = 1):
    """(potentiostat, scanner, pumps, extra). Drivers import their vendor libraries only in connect()."""
    if fake:
        from daq3.drivers.fake import FakeBench, FakePotentiostat, FakePumps, FakeScanner
        bench = FakeBench(clock, thermistors, pump_curves, seed=seed)
        return FakePotentiostat(bench), FakeScanner(bench, cfg.agilent.extra), FakePumps(bench, cfg.pumps.stop_mA), bench
    from daq3.drivers.agilent_34972a import Agilent34972A
    from daq3.drivers.ni_pumps import NiCurrentPumps
    ins, ch = cfg.instruments, cfg.agilent
    if ins.potentiostat == "none":
        from daq3.drivers.null import NoPotentiostat
        pot = NoPotentiostat()
    else:
        from daq3.drivers.biologic_vsp300 import VSP300
        pot = VSP300(ins.vsp300_address, ins.vsp300_channel, ins.vsp300_sdk_path, clock,
                     i_range=ins.vsp300_i_range, record_dt_s=ins.vsp300_record_dt_s,
                     bandwidth=ins.vsp300_bandwidth)
    scanner = Agilent34972A(ins.agilent, ins.visa_backend, ch.slot, dict(ch.thermistors), ch.cell_voltage,
                            extras=ch.extra, nplc=ch.nplc)
    pumps = NiCurrentPumps(ins.pump_channels, cfg.pumps.stop_mA, cfg.pumps.max_mA)
    return pot, scanner, pumps, None


def new_run_folder(runs_dir: Path, name: str, fake: bool) -> Path:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-")[:80] or "run"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    folder = Path(runs_dir) / f"{'SIM_' if fake else ''}{slug}_{stamp}"
    n = 1
    while folder.exists():
        n += 1
        folder = Path(runs_dir) / f"{'SIM_' if fake else ''}{slug}_{stamp}_{n}"
    return folder


def _prepare(station_path, recipe_path, recipe_text, runs_dir, *, fake, clock, speed, commands, instruments,
             on_folder, mode: str, initial_charge_C: float = 0.0):
    """Shared start of runs and manual sessions: load, new folder + DB, metadata, instruments, context."""
    cfg, recipe, thermistors, therm_sha, curves, pump_sha, steps, p = load_everything(station_path, recipe_path,
                                                                                      recipe_text)
    if mode == "run" and not p.ok:
        raise ValueError("Plan has problems; not starting:\n  " + "\n  ".join(p.problems))
    if mode == "run" and not fake and cfg.instruments.potentiostat == "none":
        raise ValueError("station.toml has potentiostat = \"none\": recipes need a potentiostat. "
                         "Use a Manual session for temperatures and pumps only.")
    extra_cals, extra_uncal = load_extra_calibrations(cfg.thermistor_calibration, cfg.agilent.extra)
    clock = clock or (FakeClock(speed) if fake else RealClock())
    name = recipe.name if mode == "run" else f"MANUAL_{recipe.name}"
    folder = new_run_folder(runs_dir, name, fake)
    store = RunStore(folder, "NORMAL" if fake else cfg.db_synchronous)
    if on_folder:
        on_folder(folder)
    (folder / "station.toml").write_text(cfg.source_text, encoding="utf-8")
    (folder / "recipe.toml").write_text(recipe.source_text, encoding="utf-8")
    store.write_meta({
        "run_id": folder.name, "name": name, "notes": recipe.notes, "area_cm2": recipe.area_cm2,
        "mode": ("SIMULATION" if fake else "LIVE") + ("_MANUAL" if mode == "manual" else ""),
        "software_version": __version__,
        "started_local": datetime.now().astimezone().isoformat(timespec="seconds"),
        "station_sha256": cfg.source_sha256, "recipe_sha256": recipe.source_sha256,
        "station_toml": cfg.source_text, "recipe_toml": recipe.source_text,
        "thermistor_calibration_sha256": therm_sha,
        "thermistor_calibration_csv": cfg.thermistor_calibration.read_text(encoding="utf-8-sig"),
        "pump_calibration_sha256": pump_sha,
        "pump_calibration_csv": cfg.pump_calibration.read_text(encoding="utf-8-sig"),
        "pump_calibration_status": {k: c.status for k, c in curves.items()},
        "station": as_dict(cfg), "recipe": as_dict(recipe),
        "initial_charge_C": initial_charge_C,
        "plan": {"t_min_s": p.t_min, "t_max_s": p.t_max, "warnings": p.warnings} if mode == "run" else None,
    })
    if mode == "run":
        store.write_plan([dict(idx=r.idx, kind=r.kind, label=r.label, params={**r.params, "rule": r.rule},
                               est_min_s=r.est_min_s, est_max_s=r.est_max_s) for r in p.rows])
    pot, scanner, pumps, extra = instruments or make_instruments(cfg, thermistors, curves, clock, fake)
    if fake and hasattr(extra, "charge"):
        extra.charge = initial_charge_C          # fake cell starts at the same state of charge
    station = Station(cfg, pot, scanner, pumps, clock, thermistors, curves, extra_cals)
    ctx = RunContext(station, store, cfg, recipe, clock, commands)
    if extra_uncal:
        ctx.event("INFO", "extra_uncalibrated", "No calibration row for extra channel(s) "
                  f"{', '.join(extra_uncal)}: logging resistance only", channels=extra_uncal)
    ctx.charge.charge_C = initial_charge_C
    return cfg, recipe, steps, p, folder, store, station, ctx, clock


def _guarded(ctx: RunContext, body) -> str:
    """Run body(); map how it ended to an outcome. Never lets an exception escape."""
    try:
        ctx.event("INFO", "connected", "Instruments connected", **ctx.station.connect())
        body()
        return "COMPLETE"
    except AbortRequested:
        ctx.event("WARN", "abort", "Aborted by user")
        return "ABORTED_BY_USER"
    except Fault as f:
        ctx.event("FAULT", "fault", str(f))
        return "FAULT"
    except BaseException as e:
        ctx.event("FAULT", "crash", repr(e), traceback=traceback.format_exc())
        return "ERROR"


def _finish(ctx: RunContext, station: Station, store: RunStore, clock, outcome: str) -> str:
    """Always: outputs off, last potentiostat points, outcome, CSV export, close."""
    errors = station.all_off()
    try:
        ctx.current_stopped()
        ctx.drain_potentiostat()
    except Exception as e:
        errors.append(f"final potentiostat read: {e!r}")
    errors += station.close()
    if errors:
        outcome = "SHUTDOWN_ERROR" if outcome == "COMPLETE" else outcome
        ctx.event("FAULT", "shutdown", "Errors while turning outputs off; CHECK HARDWARE", errors=errors)
    last = ctx.history[-1] if ctx.history else {}
    ctx.event("INFO", "run_end", outcome, final_charge_C=ctx.charge.charge_C,
              soc_A=last.get("soc_A", math.nan), soc_B=last.get("soc_B", math.nan), shutdown_errors=errors)
    store.set_status(engine_state="DONE", outcome=outcome, waiting_for="", heartbeat_unix=clock.unix(),
                     t_run_s=ctx.t_run(), last_fault="; ".join(errors) if errors else None)
    for e in store.export_csv():
        ctx.event("WARN", "export", e)
    store.close()
    return outcome


def _run_step(ctx: RunContext, idx: int, step) -> dict:
    ctx.step_idx, ctx.step_kind, ctx.step_label = idx, step.kind, step.label
    ctx.store.step_started(idx, ctx.clock.unix(), ctx.t_run())
    try:
        result = step.run(ctx)
    except BaseException as e:
        ctx.store.step_finished(idx, ctx.clock.unix(), ctx.t_run(), type(e).__name__, {"error": str(e)})
        raise
    ctx.store.step_finished(idx, ctx.clock.unix(), ctx.t_run(), "done", result)
    return result


def execute_run(station_path, recipe_path, runs_dir, *, fake: bool, clock=None, speed: float = 100.0,
                commands: queue.Queue | None = None, instruments=None, on_folder=None,
                recipe_text: str | None = None) -> tuple[Path, str]:
    """Run one experiment start to finish. Returns (run folder, outcome).

    instruments: optional (pot, scanner, pumps, extra) for tests; otherwise built from the station.
    on_folder:   optional callback with the run folder as soon as it exists (GUIs use it).
    """
    commands = commands or queue.Queue()
    cfg, recipe, steps, p, folder, store, station, ctx, clock = _prepare(
        station_path, recipe_path, recipe_text, runs_dir, fake=fake, clock=clock, speed=speed,
        commands=commands, instruments=instruments, on_folder=on_folder, mode="run")
    for w in p.warnings:
        ctx.warn(w, key=f"plan:{w}")

    def body():
        for i, step in enumerate(steps):
            _run_step(ctx, i, step)
    return folder, _finish(ctx, station, store, clock, _guarded(ctx, body))


# --------------------------------------------------------------------------- manual sessions


MANUAL_KINDS = ("set_flow", "set_pump_mA", "apply_current", "return_charge", "eis")


def build_manual_step(a: ManualAction, ctx: RunContext):
    """Turn a manual request into a normal step, after the same checks a recipe would get."""
    p, cfg, recipe = a.params, ctx.cfg, ctx.recipe
    lim = cfg.limits
    if a.kind == "set_flow":
        return SetFlow(float(p["A_ml_min"]), float(p["B_ml_min"]))
    if a.kind == "set_pump_mA":
        for name in ("A", "B"):
            mA = float(p[f"{name}_mA"])
            if not (0 <= mA <= 4.0 or 4.0 < mA <= cfg.pumps.max_mA):
                raise ValueError(f"Pump {name}: {mA:g} mA is outside 0-{cfg.pumps.max_mA:g} mA")
        return SetPumpCurrent(float(p["A_mA"]), float(p["B_mA"]))
    if a.kind in ("eis", "apply_current", "return_charge") and isinstance(ctx.station.pot, NoPotentiostat):
        raise ValueError("no potentiostat is configured (station.toml: potentiostat = \"none\")")
    if a.kind == "eis":
        return Eis(recipe.eis, "Manual EIS")
    if a.kind in ("apply_current", "return_charge"):
        mag = abs(float(p["current_A"]))
        if not 0 < mag <= lim.max_current_A:
            raise ValueError(f"Current must be between 0 and {lim.max_current_A:g} A")
        if why := current_range_problem(cfg.instruments.vsp300_i_range, mag):
            raise ValueError(why[0].upper() + why[1:])
        tol = float(p.get("tolerance_C", recipe.setup.charge_balance_tolerance_C))
        if a.kind == "return_charge":
            q = ctx.charge.charge_C
            if abs(q) <= tol:
                raise ValueError(f"Net charge {q:+.2f} C is already within ±{tol:g} C of zero")
            return ConstantCurrent(-math.copysign(mag, q), f"Return charge to 0 ({q:+.1f} C)",
                                   return_to_charge_C=0.0, tolerance_C=tol)
        current, duration = float(p["current_A"]), float(p["duration_s"])
        if not 0 < duration <= 24 * 3600:
            raise ValueError("Duration must be between 0 and 24 h")
        q_after = ctx.charge.charge_C + current * duration
        for side, el in (("A", recipe.side_A), ("B", recipe.side_B)):
            value = soc(el, q_after, recipe.current_sign_for_soc_increase)
            if not lim.soc_min < value < lim.soc_max:
                raise ValueError(f"That would take SOC {side} to {value:.3f}, outside the SOC limits")
        return ConstantCurrent(current, f"Manual {current:+g} A for {duration:g} s", duration_s=duration,
                               tolerance_C=tol)
    raise ValueError(f"Unknown manual action {a.kind!r}")


def execute_manual(station_path, recipe_path, runs_dir, *, fake: bool, clock=None, speed: float = 100.0,
                   commands: queue.Queue | None = None, instruments=None, on_folder=None,
                   recipe_text: str | None = None, initial_charge_C: float = 0.0) -> tuple[Path, str]:
    """A manual session: scan and log continuously; run each ManualAction as a step, with the same
    safety checks and logging as a recipe. Ends on EndManual (COMPLETE), ABORT, or a fault.

    initial_charge_C carries the net charge left by an earlier run, so "return charge" brings
    the electrolytes back to where that run started.
    """
    commands = commands or queue.Queue()
    cfg, recipe, _, _, folder, store, station, ctx, clock = _prepare(
        station_path, recipe_path, recipe_text, runs_dir, fake=fake, clock=clock, speed=speed,
        commands=commands, instruments=instruments, on_folder=on_folder, mode="manual",
        initial_charge_C=initial_charge_C)
    if initial_charge_C:
        ctx.event("INFO", "initial_charge", f"Session starts at net charge {initial_charge_C:+.2f} C")

    def idle():
        ctx.step_idx, ctx.step_kind, ctx.step_label = None, "manual", "Manual: idle"
        ctx.accept_manual = True
        station.pot.start_ocv(1e7)

    def body():
        n = 0
        idle()
        while True:
            ctx.tick("waiting for a manual action")
            while ctx.pending:
                cmd = ctx.pending.pop(0)
                if isinstance(cmd, EndManual):
                    return
                try:
                    step = build_manual_step(cmd, ctx)
                except (ValueError, KeyError) as e:
                    ctx.event("WARN", "manual_refused", f"Manual '{cmd.kind}' refused: {e}", params=cmd.params)
                    continue
                ctx.accept_manual = False
                station.pot.stop()
                store.add_step(n, step.kind, step.label, {**step.params(), "rule": step.rule()})
                _run_step(ctx, n, step)
                n += 1
                idle()
    return folder, _finish(ctx, station, store, clock, _guarded(ctx, body))


# --------------------------------------------------------------------------- engine thread

@dataclass(frozen=True)
class StartManual:
    station_path: Path
    runs_dir: Path
    recipe_text: str
    fake: bool = False
    speed: float = 100.0
    initial_charge_C: float = 0.0


class Engine(threading.Thread):
    """Owns all hardware for its whole life. GUIs only put commands on .commands."""

    def __init__(self):
        super().__init__(daemon=True, name="daq3-engine")
        self.commands: queue.Queue = queue.Queue()
        self.state = "IDLE"                  # IDLE | RUNNING | MANUAL
        self.run_folder: Path | None = None
        self.last_outcome: str | None = None
        self.last_error: str | None = None
        self.finished = threading.Event()

    def run(self) -> None:
        while True:
            cmd = self.commands.get()
            if isinstance(cmd, Quit):
                return
            if isinstance(cmd, (StartRun, StartManual)):
                self.state = "RUNNING" if isinstance(cmd, StartRun) else "MANUAL"
                self.last_error, self.run_folder = None, None
                self.finished.clear()
                common = dict(fake=cmd.fake, speed=cmd.speed, commands=self.commands,
                              on_folder=lambda f: setattr(self, "run_folder", f), recipe_text=cmd.recipe_text)
                try:
                    if isinstance(cmd, StartRun):
                        folder, self.last_outcome = execute_run(cmd.station_path, cmd.recipe_path, cmd.runs_dir,
                                                                **common)
                    else:
                        folder, self.last_outcome = execute_manual(cmd.station_path, None, cmd.runs_dir,
                                                                   initial_charge_C=cmd.initial_charge_C, **common)
                    self.run_folder = folder
                except Exception as e:
                    self.last_error, self.last_outcome = f"{type(e).__name__}: {e}", "NOT_STARTED"
                finally:
                    self.state = "IDLE"
                    self.finished.set()
            # Abort / Note / manual actions while idle: nothing to do
