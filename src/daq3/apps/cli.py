"""Command-line front end. Stands in for the GUI until stage 3, using the same pattern:
commands go to the engine's queue; progress is read back from the run database.

    python -m daq3 plan   --recipe recipes/quick_check.toml
    python -m daq3 run    --recipe recipes/quick_check.toml --fake --speed 200
    python -m daq3 status runs/<run folder>
    python -m daq3 report runs/<run folder>
    python -m daq3 compare runs/<run A> runs/<run B> [--out folder]
    python -m daq3 import-v2 path/to/v2_run_folder [--out runs]
    python -m daq3 gui --fake
    python -m daq3 gui                                   # live instruments
    python -m daq3 check agilent | pumps | vsp | all     # one instrument at a time, on the bench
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


def cmd_check(a) -> int:
    """Connect to real instruments one at a time and show what they return. No run folder."""
    from daq3.core.clock import RealClock
    from daq3.core.config import load_station
    from daq3.core.thermistor import load_extra_calibrations, load_thermistor_calibration, steinhart_hart
    from daq3.engine.engine import make_instruments
    cfg = load_station(a.station)
    over = {k: v for k, v in (("vsp300_i_range", a.i_range), ("vsp300_bandwidth", a.bandwidth)) if v is not None}
    if over:                                   # try a range/bandwidth without editing station.toml
        import dataclasses
        cfg = dataclasses.replace(cfg, instruments=dataclasses.replace(cfg.instruments, **over))
        print("Overrides for this check:", over)
    if a.cp_A and a.what in ("vsp", "all"):    # refuse before connecting to anything
        from daq3.core.config import current_range_problem
        if why := current_range_problem(cfg.instruments.vsp300_i_range, a.cp_A):
            print(f"REFUSED: --cp-A {a.cp_A:g}: {why}. Pass --i-range booster or lower the current.")
            return 1
    therm, _ = load_thermistor_calibration(cfg.thermistor_calibration, cfg.agilent.slot, cfg.agilent.thermistors)
    extra_cals, uncal = load_extra_calibrations(cfg.thermistor_calibration, cfg.agilent.extra)
    clock = RealClock()
    pot, scanner, pumps, _ = make_instruments(cfg, therm, {}, clock, fake=False)
    which = ("agilent", "pumps", "vsp") if a.what == "all" else (a.what,)
    a.max_current_A = cfg.limits.max_current_A
    ok = True
    for w in which:
        print(f"\n=== {w} ===")
        try:
            if w == "agilent":
                print(scanner.connect())
                cals = {**therm, **extra_cals}
                for k in range(a.scans):
                    t0 = time.monotonic()
                    raw = scanner.read()
                    dt = time.monotonic() - t0
                    print(f"-- scan {k + 1} ({dt:.2f} s)")
                    for key, v in raw.items():
                        name = key[2:]
                        line = f"   {key:<24} {v:>14.6g}"
                        if name in cals and key.startswith("R_"):
                            line += f"   -> {steinhart_hart(cals[name], v):8.3f} °C"
                        elif name in uncal:
                            line += "   (no calibration yet: resistance only)"
                        print(line)
                    if dt > cfg.sample_interval_s:
                        print(f"   WARNING: scan took longer than the {cfg.sample_interval_s:g} s scan interval; "
                              "lower nplc in station.toml")
                scanner.close()
            elif w == "pumps":
                print(pumps.connect())
                if a.pump_mA is not None:
                    print(f"Both pumps at {a.pump_mA:g} mA for {a.seconds:g} s ...")
                    pumps.set_mA(a.pump_mA, a.pump_mA)
                    time.sleep(a.seconds)
                pumps.stop()
                print(f"Pumps stopped ({cfg.pumps.stop_mA:g} mA).")
                pumps.close()
            elif w == "vsp":
                print(pot.connect())
                pot.start_ocv(a.seconds)
                t_end = time.monotonic() + a.seconds + 3
                n, t_first, last_ewe = 0, None, None
                while time.monotonic() < t_end:
                    time.sleep(1.0)
                    for p in pot.poll():
                        n += 1
                        last_ewe = p.ewe_V
                        t_first = p.t_s if t_first is None else t_first
                        print(f"   OCV  t={p.t_s - t_first:7.2f} s  Ewe={p.ewe_V * 1000:+9.3f} mV  I={p.i_A * 1000:+.4f} mA")
                pot.stop()
                print(f"{n} points; stop reason: {pot.stop_reason() or '-'}")
                if n == 0:
                    raise RuntimeError("no OCV points arrived")
                if a.cp_A:
                    _check_cp(pot, a, last_ewe)
                pot.close()
        except KeyboardInterrupt:
            print("\nStopped by Ctrl+C: current off, pumps to the stop current.")
            for drv in (pot, pumps, scanner):
                try:
                    drv.close()
                except Exception:
                    pass
            return 130
        except Exception as e:
            ok = False
            print(f"FAILED: {type(e).__name__}: {e}")
            for drv in (pot, scanner, pumps):
                try:
                    drv.close()
                except Exception:
                    pass
    return 0 if ok else 1


def _check_cp(pot, a, ocv: float) -> None:
    """Constant current through the daq3 driver, with the instrument's own voltage limit set
    v_window above (or below, for negative current) the OCV just measured."""
    i, win = a.cp_A, a.v_window
    if not 0 < abs(i) <= a.max_current_A:
        raise ValueError(f"--cp-A must be non-zero and within the station's max_current_A ({a.max_current_A:g} A)")
    if ocv is None:
        raise RuntimeError("no OCV reading, so no safe limits can be set")
    # the far side of the window stays close too, and inside the +/-2.5 V measuring range
    v_min, v_max = (ocv - 0.2, ocv + win) if i > 0 else (ocv - win, ocv + 0.2)
    v_min, v_max = max(v_min, -2.45), min(v_max, 2.45)
    print(f"\n-- CP {i * 1000:+g} mA for up to {a.cp_seconds:g} s; limits {v_min:.4f} .. {v_max:.4f} V "
          f"(OCV {ocv:.4f} V, window {win * 1000:g} mV)")
    pot.start_cp(i, a.cp_seconds, v_min, v_max)
    t0 = time.monotonic()
    t_first = None
    pts = []
    while time.monotonic() - t0 < a.cp_seconds + 5:
        time.sleep(1.0)
        for p in pot.poll():
            t_first = p.t_s if t_first is None else t_first
            pts.append(p)
            print(f"   CP   t={p.t_s - t_first:7.2f} s  Ewe={p.ewe_V * 1000:+9.3f} mV  I={p.i_A * 1000:+.4f} mA")
        if not pot.running():
            break
    reason = pot.stop_reason()
    for p in pot.poll():
        pts.append(p)
        print(f"   CP   t={p.t_s - (t_first or p.t_s):7.2f} s  Ewe={p.ewe_V * 1000:+9.3f} mV  I={p.i_A * 1000:+.4f} mA")
    pot.stop()
    print(f"CP ended after {time.monotonic() - t0:.1f} s; stop reason: {reason or '-'}")
    try:
        cv = pot.api.GetCurrentValues(pot.id_, pot.ch)
        print(f"Instrument flags: Saturation={cv.Saturation} Eoverflow={cv.Eoverflow} Ioverflow={cv.Ioverflow} "
              f"OptErr={cv.OptErr} OptPos={cv.OptPos} IRange={cv.IRange}")
    except Exception:
        pass
    for line in cp_verdict(pts, i, ocv, reason):
        print(line)


def cp_verdict(pts, i_cmd: float, ocv: float, reason: str) -> list[str]:
    """PASS/FAIL lines for a constant-current check: current tracks the command, Ewe moves with it."""
    out = []
    steady = [p for p in pts if p.i_A != 0.0][1:] or [p for p in pts if p.i_A != 0.0]
    if reason == "voltage_limit":              # a limit test: stopping is the point
        peak = max((abs(p.i_A) for p in pts), default=0.0)
        out.append("PASS: the instrument stopped the current at the voltage limit")
        if peak > 1.5 * abs(i_cmd):
            out.append(f"NOTE: current reached {peak * 1000:.1f} mA before the stop "
                       f"({peak / abs(i_cmd):.1f}x the command): a start-up overshoot")
        return out
    if not steady:
        return ["FAIL: no current was recorded"]
    i_mean = sum(p.i_A for p in steady) / len(steady)
    i_peak = max(abs(p.i_A) for p in steady)
    err = abs(i_mean - i_cmd) / abs(i_cmd)
    out.append(f"{'PASS' if err <= 0.10 else 'FAIL'}: mean current {i_mean * 1000:+.3f} mA vs "
               f"{i_cmd * 1000:+.3f} mA commanded ({err * 100:.1f}% off; limit 10%)")
    if i_peak > 1.5 * abs(i_cmd):
        out.append(f"FAIL: current peaked at {i_peak * 1000:.1f} mA, over 1.5x the command")
    dv = steady[-1].ewe_V - ocv
    same_way = dv * i_cmd > 0
    out.append(f"{'PASS' if same_way else 'FAIL'}: Ewe moved {dv * 1000:+.2f} mV "
               f"({'with' if same_way else 'AGAINST'} the current's sign)")
    if reason == "overload":
        out.append("FAIL: the potentiostat reported saturation/overflow")
    if any(line.startswith("FAIL") for line in out):
        out.append("Don't apply current to the cell until this passes: check P1+S1 on one side, P2+S2+S3 on the other.")
    return out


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
    sp = sub.add_parser("check", help="test one real instrument at a time (no run folder)")
    sp.add_argument("what", choices=["agilent", "pumps", "vsp", "all"])
    sp.add_argument("--station", default="station.toml")
    sp.add_argument("--scans", type=int, default=3, help="agilent: number of scans")
    sp.add_argument("--pump-mA", type=float, help="pumps: run both at this current, then stop")
    sp.add_argument("--seconds", type=float, default=10.0, help="pumps: how long; vsp: OCV duration")
    sp.add_argument("--cp-A", type=float, help="vsp: after the OCV, apply this current (A) through the daq3 driver")
    sp.add_argument("--cp-seconds", type=float, default=20.0, help="vsp: constant-current duration")
    sp.add_argument("--i-range", choices=["booster", "1A", "100mA", "10mA"],
                    help="vsp: current range for this check only (overrides station.toml)")
    sp.add_argument("--bandwidth", type=int, choices=range(1, 10), metavar="1-9",
                    help="vsp: control-loop bandwidth for this check only (overrides station.toml)")
    sp.add_argument("--v-window", type=float, default=0.05,
                    help="vsp: hardware voltage limit this far (V) past the OCV, in the current's direction")
    sp = sub.add_parser("import-v2", help="convert a simpleLoopV2 run folder into a v3 run folder")
    sp.add_argument("v2_folder")
    sp.add_argument("--out", default="runs")
    a = ap.parse_args(argv)
    if a.cmd == "gui":
        from daq3.apps.control.window import main as gui_main
        return gui_main(a.station, a.recipe, a.runs_dir, a.fake)
    return {"check": cmd_check, "plan": cmd_plan, "run": cmd_run, "status": cmd_status, "report": cmd_report,
            "compare": cmd_compare, "import-v2": cmd_import_v2}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
