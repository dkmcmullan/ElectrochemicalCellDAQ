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
from daq3.core.config import StationConfig, as_dict, load_recipe, load_station, parse_recipe
from daq3.core.pumps import load_pump_calibration
from daq3.core.thermistor import load_thermistor_calibration
from daq3.engine.context import Abort, AbortRequested, Fault, Note, RunContext
from daq3.engine.planning import plan
from daq3.engine.station import Station
from daq3.engine.templates import build_steps
from daq3.store.writer import RunStore

__all__ = ["Engine", "StartRun", "Abort", "Note", "Quit", "execute_run", "load_everything", "make_instruments"]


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
    if fake:
        from daq3.drivers.fake import FakeBench, FakePotentiostat, FakePumps, FakeScanner
        bench = FakeBench(clock, thermistors, pump_curves, seed=seed)
        return FakePotentiostat(bench), FakeScanner(bench), FakePumps(bench, cfg.pumps.stop_mA), bench
    raise NotImplementedError("Real instrument drivers arrive in a later stage; use fake=True for now.")


def new_run_folder(runs_dir: Path, name: str, fake: bool) -> Path:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-")[:80] or "run"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    folder = Path(runs_dir) / f"{'SIM_' if fake else ''}{slug}_{stamp}"
    n = 1
    while folder.exists():
        n += 1
        folder = Path(runs_dir) / f"{'SIM_' if fake else ''}{slug}_{stamp}_{n}"
    return folder


def execute_run(station_path, recipe_path, runs_dir, *, fake: bool, clock=None, speed: float = 100.0,
                commands: queue.Queue | None = None, instruments=None, on_folder=None,
                recipe_text: str | None = None) -> tuple[Path, str]:
    """Run one experiment start to finish. Returns (run folder, outcome).

    instruments: optional (pot, scanner, pumps, extra) for tests; otherwise built from the station.
    on_folder:   optional callback with the run folder as soon as it exists (GUIs use it).
    """
    commands = commands or queue.Queue()
    cfg, recipe, thermistors, therm_sha, curves, pump_sha, steps, p = load_everything(station_path, recipe_path,
                                                                                      recipe_text)
    if not p.ok:
        raise ValueError("Plan has problems; not starting:\n  " + "\n  ".join(p.problems))
    clock = clock or (FakeClock(speed) if fake else RealClock())

    folder = new_run_folder(runs_dir, recipe.name, fake)
    store = RunStore(folder, "NORMAL" if fake else cfg.db_synchronous)
    if on_folder:
        on_folder(folder)
    (folder / "station.toml").write_text(cfg.source_text, encoding="utf-8")
    (folder / "recipe.toml").write_text(recipe.source_text, encoding="utf-8")
    store.write_meta({
        "run_id": folder.name, "name": recipe.name, "notes": recipe.notes, "area_cm2": recipe.area_cm2,
        "mode": "SIMULATION" if fake else "LIVE", "software_version": __version__,
        "started_local": datetime.now().astimezone().isoformat(timespec="seconds"),
        "station_sha256": cfg.source_sha256, "recipe_sha256": recipe.source_sha256,
        "station_toml": cfg.source_text, "recipe_toml": recipe.source_text,
        "thermistor_calibration_sha256": therm_sha,
        "thermistor_calibration_csv": cfg.thermistor_calibration.read_text(encoding="utf-8-sig"),
        "pump_calibration_sha256": pump_sha,
        "pump_calibration_csv": cfg.pump_calibration.read_text(encoding="utf-8-sig"),
        "pump_calibration_status": {k: c.status for k, c in curves.items()},
        "station": as_dict(cfg), "recipe": as_dict(recipe),
        "plan": {"t_min_s": p.t_min, "t_max_s": p.t_max, "warnings": p.warnings},
    })
    store.write_plan([dict(idx=r.idx, kind=r.kind, label=r.label, params={**r.params, "rule": r.rule},
                           est_min_s=r.est_min_s, est_max_s=r.est_max_s) for r in p.rows])

    pot, scanner, pumps, _extra = instruments or make_instruments(cfg, thermistors, curves, clock, fake)
    station = Station(cfg, pot, scanner, pumps, clock, thermistors, curves)
    ctx = RunContext(station, store, cfg, recipe, clock, commands)
    for w in p.warnings:
        ctx.warn(w, key=f"plan:{w}")

    outcome = "ERROR"
    try:
        ctx.event("INFO", "connected", "Instruments connected", **station.connect())
        for i, step in enumerate(steps):
            ctx.step_idx, ctx.step_kind, ctx.step_label = i, step.kind, step.label
            store.step_started(i, clock.unix(), ctx.t_run())
            try:
                result = step.run(ctx)
            except BaseException as e:
                store.step_finished(i, clock.unix(), ctx.t_run(), type(e).__name__, {"error": str(e)})
                raise
            store.step_finished(i, clock.unix(), ctx.t_run(), "done", result)
        outcome = "COMPLETE"
    except AbortRequested:
        outcome = "ABORTED_BY_USER"
        ctx.event("WARN", "abort", "Aborted by user")
    except Fault as f:
        outcome = "FAULT"
        ctx.event("FAULT", "fault", str(f))
    except BaseException as e:
        outcome = "ERROR"
        ctx.event("FAULT", "crash", repr(e), traceback=traceback.format_exc())
    finally:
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
                  soc_A=last.get("soc_A", math.nan), soc_B=last.get("soc_B", math.nan),
                  shutdown_errors=errors)
        store.set_status(engine_state="DONE", outcome=outcome, waiting_for="", heartbeat_unix=clock.unix(),
                         t_run_s=ctx.t_run(), last_fault="; ".join(errors) if errors else None)
        for e in store.export_csv():
            ctx.event("WARN", "export", e)
        store.close()
    return folder, outcome


class Engine(threading.Thread):
    """Owns all hardware for its whole life. GUIs only put commands on .commands."""

    def __init__(self):
        super().__init__(daemon=True, name="daq3-engine")
        self.commands: queue.Queue = queue.Queue()
        self.state = "IDLE"
        self.run_folder: Path | None = None
        self.last_outcome: str | None = None
        self.last_error: str | None = None
        self.finished = threading.Event()

    def run(self) -> None:
        while True:
            cmd = self.commands.get()
            if isinstance(cmd, Quit):
                return
            if isinstance(cmd, StartRun):
                self.state, self.last_error, self.run_folder = "RUNNING", None, None
                self.finished.clear()
                try:
                    folder, self.last_outcome = execute_run(
                        cmd.station_path, cmd.recipe_path, cmd.runs_dir, fake=cmd.fake, speed=cmd.speed,
                        commands=self.commands, on_folder=lambda f: setattr(self, "run_folder", f),
                        recipe_text=cmd.recipe_text)
                    self.run_folder = folder
                except Exception as e:
                    self.last_error, self.last_outcome = f"{type(e).__name__}: {e}", "NOT_STARTED"
                finally:
                    self.state = "IDLE"
                    self.finished.set()
            # Abort / Note while idle: nothing to do
