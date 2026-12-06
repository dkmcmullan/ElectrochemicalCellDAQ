"""Read-only access to run databases. Used by both GUIs, the report, the CLI and notebooks.

Connections are opened with SQLite's mode=ro, so nothing here can write to,
lock or corrupt a run in progress. Readers must be on the same machine as the
file (WAL mode doesn't work over network shares or cloud-synced folders).

Notebook example:
    import pandas as pd
    from daq3.store import reader
    con = reader.open_ro("runs/<run folder>/run.db")
    df = pd.read_sql("SELECT * FROM samples", con)
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path


def open_ro(path: str | Path) -> sqlite3.Connection:
    path = Path(path)
    if path.is_dir():
        path = path / "run.db"
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout = 2000")
    return con


def latest_run(runs_dir: str | Path) -> Path | None:
    folders = [p for p in Path(runs_dir).iterdir() if (p / "run.db").exists()]
    return max(folders, key=lambda p: (p / "run.db").stat().st_mtime) if folders else None


def meta(con) -> dict:
    return {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM run")}


def status(con) -> dict:
    row = con.execute("SELECT * FROM status WHERE id = 1").fetchone()
    return dict(row) if row else {}


def steps(con) -> list[dict]:
    out = []
    for r in con.execute("SELECT * FROM steps ORDER BY idx"):
        d = dict(r)
        d["params"] = json.loads(d.pop("params_json") or "{}")
        d["result"] = json.loads(d.pop("result_json") or "null")
        out.append(d)
    return out


def samples_since(con, t_run_s: float = -1.0, columns: list[str] | None = None) -> list[dict]:
    cols = ", ".join(f'"{c}"' for c in columns) if columns else "*"
    return [dict(r) for r in con.execute(f"SELECT {cols} FROM samples WHERE t_run_s > ? ORDER BY t_run_s",
                                         (t_run_s,))]


def events_since(con, event_id: int = 0) -> list[dict]:
    return [dict(r) for r in con.execute("SELECT * FROM events WHERE id > ? ORDER BY id", (event_id,))]


def eis_spectra(con) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = {}
    for r in con.execute("SELECT * FROM eis ORDER BY step_idx, freq_Hz DESC"):
        out.setdefault(r["step_idx"], []).append(dict(r))
    return out


def aux_since(con, t_run_s: float = -1.0) -> list[dict]:
    """Extra logged-only channels as wide rows {t_run_s, name: value, ...}. Empty for older runs."""
    try:
        cur = con.execute("SELECT t_run_s, name, value FROM aux WHERE t_run_s > ? ORDER BY t_run_s", (t_run_s,))
    except sqlite3.OperationalError:
        return []
    rows: dict = {}
    for r in cur:
        rows.setdefault(r[0], {"t_run_s": r[0]})[r[1]] = r[2]
    return list(rows.values())
