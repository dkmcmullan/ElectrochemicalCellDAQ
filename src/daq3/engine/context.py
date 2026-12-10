"""RunContext: what every step uses. tick() is the single place a scan happens.

One tick = wait for the next sample time (waking early for GUI commands) ->
scan -> charge/SOC -> safety checks -> save -> fault if needed.
"""
from __future__ import annotations

import math
import queue
from collections import deque
from dataclasses import dataclass

from daq3.core.config import Recipe, StationConfig
from daq3.core.electrochem import ChargeCounter, soc
from daq3.core.stats import window
from daq3.engine import safety
from daq3.engine.station import Station
from daq3.store.writer import RunStore


class Fault(RuntimeError):
    """A safety or protocol condition that ends the run (outputs are turned off)."""


class AbortRequested(Exception):
    """The user pressed ABORT."""


@dataclass(frozen=True)
class Abort:
    pass


@dataclass(frozen=True)
class Note:
    text: str


@dataclass(frozen=True)
class ManualAction:
    """One action in a manual session, e.g. ManualAction("apply_current", {"current_A": -0.5, "duration_s": 60})."""
    kind: str
    params: dict


@dataclass(frozen=True)
class EndManual:
    pass


class RunContext:
    def __init__(self, station: Station, store: RunStore, cfg: StationConfig, recipe: Recipe,
                 clock, commands: queue.Queue):
        self.station, self.store, self.cfg, self.recipe = station, store, cfg, recipe
        self.clock, self.commands = clock, commands
        self.t0 = clock.now()
        self.charge = ChargeCounter()
        self.current_cmd = 0.0
        self.current_on_at = math.nan
        self.step_idx: int | None = None
        self.step_kind = ""
        self.step_label = ""
        self.history: deque[dict] = deque()
        self._warned: set[str] = set()
        self.warning_count = 0
        self.last_warning = ""
        self.next_sample = self.t0
        self.last_scan_t = self.t0
        self.baselines: dict = {}
        self.accept_manual = False          # True only while a manual session is idle
        self.pending: list = []             # manual commands waiting for the session loop
        horizon = max(cfg.stability.window_s, cfg.ocv_stability.window_s,
                      recipe.sequence.pre_pump_baseline_s)
        self._keep_s = horizon + 4 * cfg.limits.max_sample_gap_s

    # ---- time
    def t_run(self) -> float:
        return self.clock.now() - self.t0

    # ---- logging
    def event(self, level: str, kind: str, message: str, **details) -> None:
        self.store.event(self.clock.unix(), self.t_run(), self.step_idx, level, kind, message, details)

    def warn(self, message: str, key: str | None = None, **details) -> None:
        """Log a warning once per key per run. warning_count counts distinct warnings."""
        key = key or message
        if key not in self._warned:
            self._warned.add(key)
            self.warning_count += 1
            self.last_warning = message
            self.event("WARN", key, message, **details)

    # ---- the heartbeat
    def tick(self, waiting_for: str = "", wake_at: float | None = None, strict: bool = True) -> dict:
        self._wait(self.next_sample if wake_at is None else min(self.next_sample, wake_at))
        s, points = self.station.scan()
        self.charge.add(points)
        q = self.charge.charge_C
        sign = self.recipe.current_sign_for_soc_increase
        now = s.pop("t_engine")
        aux = s.pop("aux", {})
        gap = now - self.last_scan_t
        self.last_scan_t = now
        s.update(t_unix=self.clock.unix(), t_run_s=now - self.t0, step_idx=self.step_idx,
                 step_kind=self.step_kind, I_cmd_A=self.current_cmd, Q_C=q,
                 soc_A=soc(self.recipe.side_A, q, sign), soc_B=soc(self.recipe.side_B, q, sign))

        faults, warnings = safety.check(
            s, self.cfg.limits, current_cmd=self.current_cmd,
            current_on_for_s=now - self.current_on_at if self.current_cmd else 0.0,
            gap_s=gap if len(self.history) else 0.0, sample_interval_s=self.cfg.sample_interval_s)
        if not strict:                       # preflight: the step judges the readings itself
            faults = []
        for key, msg in warnings:
            self.warn(msg, key=key)

        self.store.write_scan(s, points, self.t0, dict(
            engine_state="RUNNING", step_idx=self.step_idx, step_label=self.step_label,
            waiting_for=waiting_for, heartbeat_unix=s["t_unix"], t_run_s=s["t_run_s"],
            warning_count=self.warning_count, last_warning=self.last_warning), aux=aux)

        self.history.append(s)
        while self.history and s["t_run_s"] - self.history[0]["t_run_s"] > self._keep_s:
            self.history.popleft()

        if faults:
            self.station.pot.stop()          # physical stop before anything else
            self.current_cmd = 0.0
            raise Fault("; ".join(faults))

        self.next_sample += self.cfg.sample_interval_s
        if self.next_sample < self.clock.now():
            self.next_sample = self.clock.now()    # fell behind: no catch-up bursts
        return s

    def _wait(self, until: float) -> None:
        while True:
            remaining = until - self.clock.now()
            cmd = self.clock.wait_for(self.commands, remaining)
            if cmd is None:
                return
            if isinstance(cmd, Abort):
                raise AbortRequested()
            if isinstance(cmd, Note):
                self.event("NOTE", "note", cmd.text)
            elif isinstance(cmd, (ManualAction, EndManual)) and self.accept_manual:
                self.pending.append(cmd)
                return                       # wake the session loop now
            elif isinstance(cmd, ManualAction):
                self.event("WARN", "busy", f"Ignored manual '{cmd.kind}': another action is still running")
            else:
                self.event("WARN", "ignored_command", f"Ignored {type(cmd).__name__} while a run is active")

    # ---- helpers for steps
    def wait_until(self, t: float) -> None:
        """Sleep until engine time t without scanning (still honours Abort and Note)."""
        while self.clock.now() < t:
            self._wait(t)

    def window(self, seconds: float, since_t_run: float = -1.0) -> list[dict]:
        """Samples from the last `seconds`, ignoring anything before `since_t_run`
        (steps pass their own start, so a window never mixes in the previous step, as in v2)."""
        return [r for r in window(list(self.history), seconds) if r["t_run_s"] >= since_t_run]

    def current_started(self, amps: float) -> None:
        self.current_cmd = amps
        self.current_on_at = self.clock.now()

    def current_stopped(self) -> None:
        self.current_cmd = 0.0

    def drain_potentiostat(self) -> None:
        """Collect any potentiostat points not yet polled (end of a step or run)."""
        points = self.station.pot.poll()
        if points:
            self.charge.add(points)
            self.store.write_pot_points(points, self.t0)
