"""Incremental, read-only view of one run database. The GUI polls it once a second.

The control window gets its data exactly the way the web viewer will: by reading
run.db. What's on screen is what's saved.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from daq3.store import reader


class RunFeed:
    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self.con = None
        self.samples: list[dict] = []
        self.events: list[dict] = []
        self.steps: list[dict] = []
        self.status: dict = {}
        self.meta: dict = {}
        self.spectra: dict[int, list[dict]] = {}     # EIS sweeps by step index
        self.eis_changed = False                     # set by poll() when a sweep was added
        self._last_t = -1.0
        self._last_event = 0
        self._steps_sig = None

    def _connect(self) -> bool:
        if self.con is None and (self.folder / "run.db").exists():
            try:
                self.con = reader.open_ro(self.folder)
                self.meta = reader.meta(self.con)
            except Exception:
                self.con = None
        return self.con is not None

    def poll(self) -> tuple[list[dict], list[dict], bool]:
        """New samples, new events, and whether the step table changed since the last poll."""
        if not self._connect():
            return [], [], False
        try:
            new_s = reader.samples_since(self.con, self._last_t)
            aux = {r.pop("t_run_s"): r for r in reader.aux_since(self.con, self._last_t)} if new_s else {}
            for r in new_s:
                r["aux"] = aux.get(r["t_run_s"], {})
            new_e = reader.events_since(self.con, self._last_event)
            self.status = reader.status(self.con)
            steps = reader.steps(self.con)
            spectra = reader.eis_spectra(self.con) if self._eis_due(steps) else None
        except Exception:
            return [], [], False          # writer mid-checkpoint; try again next tick
        if new_s:
            self._last_t = new_s[-1]["t_run_s"]
            self.samples.extend(new_s)
        if new_e:
            self._last_event = new_e[-1]["id"]
            self.events.extend(new_e)
        self.eis_changed = spectra is not None and spectra.keys() != self.spectra.keys()
        if self.eis_changed:
            self.spectra = spectra
        sig = [(s["idx"], s["outcome"], s["started_run_s"]) for s in steps]
        changed = sig != self._steps_sig
        self._steps_sig, self.steps = sig, steps
        if not self.meta:
            self.meta = reader.meta(self.con)
        return new_s, new_e, changed

    def _eis_due(self, steps: list[dict]) -> bool:
        """Re-read the eis table only when an EIS step has finished that isn't loaded yet."""
        return any(s["kind"] == "eis" and s.get("outcome") and s["idx"] not in self.spectra for s in steps)

    def eis_rows(self) -> list[dict]:
        """One entry per EIS sweep so far, oldest first: step, time, conditions, result and spectrum."""
        out, column = [], ""
        for s in self.steps:
            if s["kind"] == "set_flow":
                column = s["label"]
            if s["kind"] != "eis" or s["idx"] not in self.spectra:
                continue
            res = s.get("result") or {}
            out.append({"idx": s["idx"], "label": s["label"], "column": column, "t_run_s": s.get("started_run_s"),
                        "t_unix": s.get("ended_unix"), "result": res, "spectrum": self.spectra[s["idx"]]})
        return out

    def heartbeat_age_s(self) -> float | None:
        hb = self.status.get("heartbeat_unix")
        return None if hb is None else time.time() - hb

    def close(self):
        if self.con is not None:
            self.con.close()
            self.con = None


def last_final_charge(runs_dir: Path) -> tuple[str, float] | None:
    """(run folder name, net charge at its end) for the most recent finished run or session."""
    runs_dir = Path(runs_dir)
    if not runs_dir.exists():
        return None
    folders = sorted((p for p in runs_dir.iterdir() if (p / "run.db").exists()),
                     key=lambda p: (p / "run.db").stat().st_mtime, reverse=True)
    for folder in folders:
        con = reader.open_ro(folder)
        try:
            for e in reversed(reader.events_since(con)):
                if e["kind"] == "run_end":
                    q = json.loads(e["details_json"] or "{}").get("final_charge_C")
                    if q is not None:
                        return folder.name, float(q)
        finally:
            con.close()
    return None
