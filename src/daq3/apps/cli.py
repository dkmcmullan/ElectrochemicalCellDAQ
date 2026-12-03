"""Command-line front end. Stands in for the GUI until stage 3, using the same pattern:
commands go to the engine's queue; progress is read back from the run database.

    python -m daq3 plan   --recipe recipes/quick_check.toml
    python -m daq3 run    --recipe recipes/quick_check.toml --fake --speed 200
    python -m daq3 status runs/<run folder>
    python -m daq3 report runs/<run folder>
    python -m daq3 compare runs/<run A> runs/<run B> [--out folder]
    python -m daq3 import-v2 path/to/v2_run_folder [--out runs]
    python -m daq3 gui --fake
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

from daq3.engine.engine import Abort, Engine, Quit, StartRun, load_everything
from daq3.engine.planning import format_plan
from daq3.store import reader


def _hms(s):
    s = s or 0
    return f"{int(s // 3600)}:{int(s % 3600 // 60):02d}:{int(s % 60):02d}"


def cmd_plan(a) -> int:
    *_, p = load_everything(a.station, a.recipe)
    print(format_plan(p))
    return 0 if p.ok else 1


def cmd_status(a) -> int:
    con = reader.open_ro(a.run)
    st, m = reader.status(con), reader.meta(con)
    print(f"{m.get('run_id')}  [{m.get('mode')}]  state={st['engine_state']}  outcome={st['outcome']}  "
          f"t={_hms(st['t_run_s'])}  warnings={st['warning_count']}")
    for s in reader.steps(con):
        res = s["result"] or {}
        extra = ""
        if s["kind"] == "eis" and "hfr_ohm" in res:
            extra = f"HFR {res['hfr_ohm'] * 1000:.1f} mΩ, R_pol {res['r_pol_ohm'] * 1000:.1f} mΩ"
        elif s["kind"] == "equilibrate":
            extra = "stable" if res.get("stable") else ("TIMED OUT" if res else "")
        elif s["kind"] == "constant_current" and res:
            extra = f"{res.get('charge_C', 0):+.2f} C, ends Q={res.get('net_charge_C', 0):+.2f} C"
        print(f"{s['idx']:>3} {s['label']:<24} {s['outcome'] or '':<14} {extra}")
    for e in reader.events_since(con):
        if e["level"] in ("WARN", "FAULT", "NOTE"):
            print(f"  {_hms(e['t_run_s'])} {e['level']:<5} {e['message']}")
    return 0


def cmd_report(a) -> int:
    from daq3.apps.report import build_report
    out = build_report(a.run, min_pulse_s=a.min_pulse_s)
    print(f"Report written to {out}")
    return 0


def cmd_compare(a) -> int:
    from daq3.apps.report import compare_runs
    out = compare_runs(a.run_a, a.run_b, a.out)
    print(f"Comparison written to {out}")
    return 0


def cmd_import_v2(a) -> int:
    from daq3.apps.import_v2 import import_v2
    folder = import_v2(Path(a.v2_folder), Path(a.out))
    print(f"Imported to {folder}")
    return 0


def cmd_run(a) -> int:
    engine = Engine()
    engine.start()
    engine.commands.put(StartRun(Path(a.station), Path(a.recipe), Path(a.runs_dir), fake=a.fake, speed=a.speed))
    print("Starting… Ctrl+C aborts (current off, pumps off).")
    con = None
    last_line = ""
    try:
        while True:
            time.sleep(1.0)
            if engine.last_error:
                print("Not started:", engine.last_error)
                return 2
            if engine.run_folder and con is None and (engine.run_folder / "run.db").exists():
                con = reader.open_ro(engine.run_folder)
                print("Run folder:", engine.run_folder)
            if con is not None:
                st = reader.status(con)
                line = (f"[{_hms(st['t_run_s'])}] step {st['step_idx']}: {st['step_label'] or ''} | "
                        f"{st['waiting_for'] or ''} | warnings {st['warning_count']}")
                if line != last_line:
                    print(line[:160], flush=True)
                    last_line = line
            if engine.finished.is_set() and engine.state == "IDLE" and (engine.run_folder or engine.last_error):
                break
    except KeyboardInterrupt:
        print("\nABORT requested")
        engine.commands.put(Abort())
        engine.finished.wait()
    print(f"Finished: {engine.last_outcome}  ({engine.run_folder})")
    engine.commands.put(Quit())
    if con is not None:
        con.close()
    if engine.run_folder and not a.no_report:
        # Separate process: a plotting problem can never affect the run or its data.
        r = subprocess.run([sys.executable, "-m", "daq3", "report", str(engine.run_folder)])
        if r.returncode:
            print("Report failed; the run data is unaffected. Retry with: python -m daq3 report", engine.run_folder)
    return 0 if engine.last_outcome == "COMPLETE" else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="daq3", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "run"):
        sp = sub.add_parser(name)
        sp.add_argument("--station", default="station.toml")
        sp.add_argument("--recipe", required=True)
        if name == "run":
            sp.add_argument("--runs-dir", default="runs")
            sp.add_argument("--fake", action="store_true", help="simulated instruments (no hardware)")
            sp.add_argument("--speed", type=float, default=100.0, help="fake only: simulated s per real s; 0 = flat out")
            sp.add_argument("--no-report", action="store_true", help="skip the automatic post-run report")
    sp = sub.add_parser("status")
    sp.add_argument("run", help="run folder or run.db")
    sp = sub.add_parser("report", help="build the post-run report in RUN/report/")
    sp.add_argument("run")
    sp.add_argument("--min-pulse-s", type=float, default=300.0, help="shorter current steps (ASR probes) are skipped")
    sp = sub.add_parser("compare", help="overlay pulse-aligned traces of two runs")
    sp.add_argument("run_a")
    sp.add_argument("run_b")
    sp.add_argument("--out")
    sp = sub.add_parser("gui", help="open the control window")
    sp.add_argument("--station", default="station.toml")
    sp.add_argument("--recipe", default="recipes/quick_check.toml")
    sp.add_argument("--runs-dir", default="runs")
    sp.add_argument("--fake", action="store_true", help="simulated instruments (no hardware)")
    sp = sub.add_parser("import-v2", help="convert a simpleLoopV2 run folder into a v3 run folder")
    sp.add_argument("v2_folder")
    sp.add_argument("--out", default="runs")
    a = ap.parse_args(argv)
    if a.cmd == "gui":
        from daq3.apps.control.window import main as gui_main
        return gui_main(a.station, a.recipe, a.runs_dir, a.fake)
    if a.cmd == "run" and not a.fake:
        print("Live hardware isn't supported yet (stage 4). Use --fake.")
        return 2
    return {"plan": cmd_plan, "run": cmd_run, "status": cmd_status, "report": cmd_report,
            "compare": cmd_compare, "import-v2": cmd_import_v2}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
