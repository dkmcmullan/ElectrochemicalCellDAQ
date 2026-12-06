"""The only code that writes a run database. Used by the engine thread only.

One SQLite file per run, in WAL mode: readers (GUIs, notebooks) never block
this writer and see consistent snapshots. Every scan is one committed
transaction, so a crash loses at most the scan in progress.
"""
from __future__ import annotations

import csv
import json
import math
import sqlite3
from pathlib import Path
from typing import Any, Iterable

from daq3.core.measurements import SAMPLE_COLUMNS, EisPoint, PotPoint

SCHEMA = f"""
CREATE TABLE run        (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE steps      (idx INTEGER PRIMARY KEY, kind TEXT, label TEXT, params_json TEXT,
                         est_min_s REAL, est_max_s REAL,
                         started_unix REAL, ended_unix REAL, started_run_s REAL, ended_run_s REAL,
                         outcome TEXT, result_json TEXT);
CREATE TABLE samples    ({", ".join(f'"{c}"' for c in SAMPLE_COLUMNS)});
CREATE TABLE aux        (t_run_s REAL, name TEXT, value REAL);   -- extra logged-only channels, long format
CREATE TABLE pot_points (t_run_s REAL, ewe_V REAL, i_A REAL, technique_id INTEGER, technique TEXT);
CREATE TABLE eis        (step_idx INTEGER, freq_Hz REAL, re_ohm REAL, im_ohm REAL);
CREATE TABLE events     (id INTEGER PRIMARY KEY, t_unix REAL, t_run_s REAL, step_idx INTEGER,
                         level TEXT, kind TEXT, message TEXT, details_json TEXT);
CREATE TABLE status     (id INTEGER PRIMARY KEY CHECK (id = 1), engine_state TEXT, step_idx INTEGER,
                         step_label TEXT, waiting_for TEXT, heartbeat_unix REAL, t_run_s REAL,
                         warning_count INTEGER, last_warning TEXT, last_fault TEXT, outcome TEXT);
CREATE INDEX samples_t ON samples (t_run_s);
CREATE INDEX aux_t ON aux (t_run_s);
CREATE INDEX pot_t ON pot_points (t_run_s);
CREATE INDEX events_t ON events (t_unix);
"""


def _clean(v: Any) -> Any:
    """NaN/inf -> NULL, so every reader sees 'missing' the same way."""
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v


def to_json(obj: Any) -> str:
    def fix(x):
        if isinstance(x, float):
            return x if math.isfinite(x) else None
        if isinstance(x, dict):
            return {str(k): fix(v) for k, v in x.items()}
        if isinstance(x, (list, tuple)):
            return [fix(v) for v in x]
        return x
    return json.dumps(fix(obj), default=str, allow_nan=False)


class RunStore:
    def __init__(self, folder: Path, synchronous: str = "FULL"):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=False)
        self.path = self.folder / "run.db"
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(f"PRAGMA synchronous={synchronous}")
        self.db.executescript(SCHEMA)
        self.db.execute("INSERT INTO status (id, engine_state, warning_count) VALUES (1, 'STARTING', 0)")
        self._t0_unix = None

    # ---- setup
    def write_meta(self, meta: dict[str, Any]) -> None:
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO run VALUES (?, ?)",
                                [(k, v if isinstance(v, str) else to_json(v)) for k, v in meta.items()])

    def write_plan(self, steps: Iterable[dict]) -> None:
        with self.db:
            self.db.executemany(
                "INSERT INTO steps (idx, kind, label, params_json, est_min_s, est_max_s) VALUES (?,?,?,?,?,?)",
                [(s["idx"], s["kind"], s["label"], to_json(s["params"]), s["est_min_s"], s["est_max_s"])
                 for s in steps])

    # ---- every scan (one transaction)
    def write_scan(self, sample: dict, pot_points: list[PotPoint], t0: float, status: dict,
                   aux: dict | None = None) -> None:
        cols = SAMPLE_COLUMNS
        self.db.execute("BEGIN")
        try:
            self.db.execute(f"INSERT INTO samples VALUES ({','.join('?' * len(cols))})",
                            [_clean(sample.get(c)) for c in cols])
            self.db.executemany("INSERT INTO pot_points VALUES (?,?,?,?,?)",
                                [(p.t_s - t0, _clean(p.ewe_V), _clean(p.i_A), p.technique_id, p.technique)
                                 for p in pot_points])
            if aux:
                self.db.executemany("INSERT INTO aux VALUES (?,?,?)",
                                    [(sample.get("t_run_s"), k, _clean(v)) for k, v in aux.items()])
            self._status(status)
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def write_samples(self, samples: Iterable[dict]) -> None:
        """Bulk insert in one transaction (importers; the engine uses write_scan)."""
        cols = SAMPLE_COLUMNS
        with self.db:
            self.db.execute("BEGIN")
            self.db.executemany(f"INSERT INTO samples VALUES ({','.join('?' * len(cols))})",
                                ([_clean(s.get(c)) for c in cols] for s in samples))

    def write_pot_points(self, pot_points: list[PotPoint], t0: float) -> None:
        with self.db:
            self.db.executemany("INSERT INTO pot_points VALUES (?,?,?,?,?)",
                                [(p.t_s - t0, _clean(p.ewe_V), _clean(p.i_A), p.technique_id, p.technique)
                                 for p in pot_points])

    def set_status(self, **fields) -> None:
        with self.db:
            self._status(fields)

    def _status(self, fields: dict) -> None:
        if fields:
            sets = ", ".join(f"{k} = ?" for k in fields)
            self.db.execute(f"UPDATE status SET {sets} WHERE id = 1", [_clean(v) for v in fields.values()])

    # ---- events, steps, EIS
    def event(self, t_unix: float, t_run_s: float, step_idx: int | None, level: str, kind: str,
              message: str, details: dict | None = None) -> None:
        with self.db:
            self.db.execute("INSERT INTO events (t_unix, t_run_s, step_idx, level, kind, message, details_json) "
                            "VALUES (?,?,?,?,?,?,?)",
                            (t_unix, t_run_s, step_idx, level, kind, message, to_json(details or {})))

    def add_step(self, idx: int, kind: str, label: str, params: dict) -> None:
        """Append one step row (manual sessions build their step list as they go)."""
        with self.db:
            self.db.execute("INSERT INTO steps (idx, kind, label, params_json) VALUES (?,?,?,?)",
                            (idx, kind, label, to_json(params)))

    def step_started(self, idx: int, t_unix: float, t_run_s: float) -> None:
        with self.db:
            self.db.execute("UPDATE steps SET started_unix = ?, started_run_s = ? WHERE idx = ?",
                            (t_unix, t_run_s, idx))

    def step_finished(self, idx: int, t_unix: float, t_run_s: float, outcome: str, result: dict) -> None:
        with self.db:
            self.db.execute("UPDATE steps SET ended_unix = ?, ended_run_s = ?, outcome = ?, result_json = ? "
                            "WHERE idx = ?", (t_unix, t_run_s, outcome, to_json(result), idx))

    def write_eis(self, step_idx: int, spectrum: list[EisPoint]) -> None:
        with self.db:
            self.db.executemany("INSERT INTO eis VALUES (?,?,?,?)",
                                [(step_idx, p.freq_Hz, p.re_ohm, p.im_ohm) for p in spectrum])

    # ---- end of run
    def export_csv(self) -> list[str]:
        """Write each table to CSV next to the DB, for people who just want spreadsheets."""
        errors = []
        for table in ("samples", "events", "steps", "eis", "pot_points"):
            try:
                cur = self.db.execute(f"SELECT * FROM {table}")
                with (self.folder / f"{table}.csv").open("w", newline="", encoding="utf-8") as f:
                    w = csv.writer(f)
                    w.writerow([d[0] for d in cur.description])
                    w.writerows(cur)
            except Exception as e:
                errors.append(f"{table}.csv: {e}")
        try:
            names = [r[0] for r in self.db.execute("SELECT DISTINCT name FROM aux ORDER BY name")]
            if names:
                rows: dict = {}
                for t, n, v in self.db.execute("SELECT t_run_s, name, value FROM aux ORDER BY t_run_s"):
                    rows.setdefault(t, {})[n] = v
                with (self.folder / "aux.csv").open("w", newline="", encoding="utf-8") as f:
                    w = csv.writer(f)
                    w.writerow(["t_run_s", *names])
                    w.writerows([t, *(r.get(n) for n in names)] for t, r in rows.items())
        except Exception as e:
            errors.append(f"aux.csv: {e}")
        return errors

    def close(self) -> None:
        try:
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            self.db.close()
