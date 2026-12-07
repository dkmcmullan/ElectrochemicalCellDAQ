"""Thermistor bath calibration: capture points, fit Steinhart-Hart, write the CSV.

All thermistors share a stirred bath with the NIST-traceable reference. At each
bath temperature, once it has settled:

  1. Capture a point (averages N scans per channel, logs it with your reference):
       python tools/thermistor_cal.py capture --scans 60
     It asks for the reference reading before the scans and again after them
     (or pass --ref-start up front; --ref for a single reading, no prompts).

     Or import a point you already logged with `daq3 check agilent`:
       python tools/thermistor_cal.py import cal_15C.txt --ref-start 15.012 --ref-end 15.010

  2. See what you have so far:
       python tools/thermistor_cal.py points

  3. After 3+ points (5 recommended), fit and preview; add --write to update
     calibration/temperature_calibration.csv (only the fitted channels' rows change):
       python tools/thermistor_cal.py fit
       python tools/thermistor_cal.py fit --write

Points go to calibration/thermistor_points.csv (one row per channel per point),
so a point is never lost and the fit can be re-run any time. Model, same as v2:
    1/T[K] = c0 + c1*ln(R) + c2*ln(R)^3

2-wire channels (the jacket thermistors, kind = "RES") include their lead
resistance in R. The fit absorbs it, so don't change those leads after calibrating.
"""
from __future__ import annotations

import argparse
import csv
import math
import re
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

POINT_FIELDS = ["point_id", "captured_at", "ref_C", "ref_start_C", "ref_end_C", "name", "channel", "wiring",
                "n_scans", "mean_ohm", "std_ohm", "drift_ohm", "source"]
CAL_FIELDS = ["sensor_name", "sensor_type", "measurement_channel", "sense_channel", "model", "coefficient_0",
              "coefficient_1", "coefficient_2", "rms_error_C", "max_abs_error_C", "n_points", "reference_min_C",
              "reference_max_C"]


# ---------------------------------------------------------------- channel map
def channel_map(station: Path) -> dict[str, tuple[int, str]]:
    """{name: (measurement channel, 'FRES'|'RES')} for every resistance channel in station.toml."""
    from daq3.core.config import load_station
    cfg = load_station(station)
    out = {name: (cfg.agilent.channel(local), "FRES") for name, local in cfg.agilent.thermistors.items()}
    for x in cfg.agilent.extra:
        if x.kind in ("RES", "FRES"):
            out[x.name] = (x.channel, x.kind)
    return out


# ---------------------------------------------------------------- points file
def reference(a) -> tuple[float, float, float]:
    if a.ref is not None:
        return a.ref, a.ref, a.ref
    if a.ref_start is None or a.ref_end is None:
        sys.exit("Give --ref, or both --ref-start and --ref-end (reference °C at the start and end of the capture).")
    if abs(a.ref_end - a.ref_start) > 0.02:
        print(f"WARNING: the reference moved {a.ref_end - a.ref_start:+.3f} °C during the capture; "
              "the bath may not be settled.")
    return (a.ref_start + a.ref_end) / 2, a.ref_start, a.ref_end


def summarize(samples: dict[str, list[float]], chmap, ref, source: str, label: str | None) -> list[dict]:
    ref_C, r0, r1 = ref
    pid = label or f"{ref_C:.2f}C_{datetime.now():%H%M%S}"
    now = datetime.now().isoformat(timespec="seconds")
    rows = []
    for name, vals in samples.items():
        if name not in chmap:
            continue
        good = [v for v in vals if math.isfinite(v) and 0 < v < 1e30]
        if len(good) < len(vals):
            print(f"WARNING: {name}: {len(vals) - len(good)} overload/invalid readings dropped")
        if not good:
            print(f"WARNING: {name}: no valid readings, skipped")
            continue
        k = max(1, len(good) // 5)                    # drift = mean of last fifth - mean of first fifth
        drift = statistics.fmean(good[-k:]) - statistics.fmean(good[:k])
        ch, wiring = chmap[name]
        rows.append({"point_id": pid, "captured_at": now, "ref_C": f"{ref_C:.4f}", "ref_start_C": f"{r0:.4f}",
                     "ref_end_C": f"{r1:.4f}", "name": name, "channel": ch, "wiring": wiring, "n_scans": len(good),
                     "mean_ohm": f"{statistics.fmean(good):.6g}",
                     "std_ohm": f"{statistics.stdev(good) if len(good) > 1 else 0.0:.4g}",
                     "drift_ohm": f"{drift:.4g}", "source": source})
    return rows


def append_points(path: Path, rows: list[dict]) -> None:
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, POINT_FIELDS)
        if new:
            w.writeheader()
        w.writerows(rows)
    print(f"\nPoint '{rows[0]['point_id']}' (ref {rows[0]['ref_C']} °C) saved to {path}:")
    for r in rows:
        mean, std, drift = float(r["mean_ohm"]), float(r["std_ohm"]), float(r["drift_ohm"])
        flag = ""
        # a thermistor near 25 °C changes ~4 %/K, so 0.01 K is ~4e-4 of R
        if abs(drift) / mean > 4e-4:
            flag = "   <- drifting more than ~0.01 K; is the bath settled?"
        print(f"   {r['name']:<14} ch{r['channel']}  {mean:>12.6g} ohm  sd {std:.3g}  drift {drift:+.3g}  "
              f"n={r['n_scans']}{flag}")


def read_points(path: Path) -> list[dict]:
    if not path.exists():
        sys.exit(f"No points yet ({path} does not exist).")
    return list(csv.DictReader(path.read_text(encoding="utf-8-sig").splitlines()))


# ---------------------------------------------------------------- commands
def ask_float(prompt: str) -> float:
    while True:
        try:
            return float(input(prompt).strip())
        except ValueError:
            print("  enter a number, e.g. 15.179")


def cmd_capture(a) -> int:
    from daq3.core.config import load_station
    from daq3.core.thermistor import load_thermistor_calibration
    from daq3.core.clock import RealClock
    from daq3.engine.engine import make_instruments
    if a.ref is None and a.ref_start is None:
        a.ref_start = ask_float("Reference thermometer now (°C): ")
    chmap = channel_map(a.station)
    cfg = load_station(a.station)
    therm, _ = load_thermistor_calibration(cfg.thermistor_calibration, cfg.agilent.slot, cfg.agilent.thermistors)
    _, scanner, _, _ = make_instruments(cfg, therm, {}, RealClock(), fake=False)
    print(scanner.connect())
    samples: dict[str, list[float]] = {}
    try:
        for k in range(a.scans):
            raw = scanner.read()
            for key, v in raw.items():
                if key.startswith("R_"):
                    samples.setdefault(key[2:], []).append(v)
            print(f"\r  scan {k + 1}/{a.scans}", end="", flush=True)
            if a.interval > 0 and k < a.scans - 1:
                time.sleep(a.interval)
    finally:
        scanner.close()
    print()
    if a.ref is None and a.ref_end is None:
        a.ref_end = ask_float("Scans done. Reference thermometer now (°C): ")
    ref = reference(a)
    append_points(a.points, summarize(samples, chmap, ref, "capture", a.label))
    return 0


_LINE = re.compile(r"^\s*R_(\w+)\s+([-+0-9.eEinfINF]+)")


def decode_log(path: Path) -> str:
    raw = path.read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):          # PowerShell's default '>' / Out-File is UTF-16
        return raw.decode("utf-16")
    return raw.decode("utf-8-sig", errors="replace")


def cmd_import(a) -> int:
    ref = reference(a)
    chmap = channel_map(a.station)
    samples: dict[str, list[float]] = {}
    for line in decode_log(a.file).splitlines():
        m = _LINE.match(line)
        if m:
            samples.setdefault(m.group(1), []).append(float(m.group(2)))
    if not samples:
        sys.exit(f"No 'R_<name>  <ohms>' lines found in {a.file}. Is it `daq3 check agilent` output?")
    unknown = sorted(set(samples) - set(chmap))
    if unknown:
        print(f"Ignoring channels not in {a.station}: {', '.join(unknown)}")
    append_points(a.points, summarize(samples, chmap, ref, f"import:{a.file.name}", a.label))
    return 0


def cmd_points(a) -> int:
    rows = read_points(a.points)
    pids = list(dict.fromkeys(r["point_id"] for r in rows))
    names = list(dict.fromkeys(r["name"] for r in rows))
    by = {(r["point_id"], r["name"]): r for r in rows}       # a re-captured point id: last one wins
    print(f"{'point':<20} {'ref °C':>9}  " + "  ".join(f"{n[:12]:>12}" for n in names))
    for p in pids:
        ref = next(r["ref_C"] for r in rows if r["point_id"] == p)
        cells = [f"{float(by[(p, n)]['mean_ohm']):>12.6g}" if (p, n) in by else f"{'-':>12}" for n in names]
        print(f"{p:<20} {float(ref):>9.3f}  " + "  ".join(cells))
    print(f"\n{len(pids)} point(s). Fit needs 3 per channel; 5 or more spread over the working range is better.")
    return 0


def fit_sh(R: list[float], T_C: list[float]):
    import numpy as np
    lr = np.log(np.asarray(R, float))
    y = 1.0 / (np.asarray(T_C, float) + 273.15)
    A = np.column_stack([np.ones_like(lr), lr, lr ** 3])
    c, *_ = np.linalg.lstsq(A, y, rcond=None)
    T_fit = 1.0 / (A @ c) - 273.15
    resid = T_fit - np.asarray(T_C, float)
    return c, resid


def cmd_fit(a) -> int:
    rows = read_points(a.points)
    excluded = set(a.exclude or [])
    by = {}
    for r in rows:
        if r["point_id"] in excluded:
            continue
        by[(r["point_id"], r["name"])] = r                    # re-captured point id: last one wins
    chans: dict[str, list[dict]] = {}
    for r in by.values():
        chans.setdefault(r["name"], []).append(r)

    fitted = {}
    print(f"{'channel':<16} {'n':>2}  {'c0':>14} {'c1':>14} {'c2':>14}   rms °C   max °C   range °C")
    for name, rr in chans.items():
        rr.sort(key=lambda r: float(r["ref_C"]))
        if len(rr) < 3:
            print(f"{name:<16} {len(rr):>2}  needs 3+ points, skipped")
            continue
        T = [float(r["ref_C"]) for r in rr]
        c, resid = fit_sh([float(r["mean_ohm"]) for r in rr], T)
        rms = float(math.sqrt(sum(float(x) ** 2 for x in resid) / len(resid)))
        mx = float(max(abs(float(x)) for x in resid))
        print(f"{name:<16} {len(rr):>2}  {c[0]:>14.8g} {c[1]:>14.8g} {c[2]:>14.8g}   {rms:6.4f}   {mx:6.4f}"
              f"   {min(T):.2f}-{max(T):.2f}")
        if a.verbose or mx > 0.05:
            for r, e in zip(rr, resid):
                print(f"      {r['point_id']:<20} ref {float(r['ref_C']):8.3f}  fit error {e:+.4f} °C")
        ch, wiring = int(rr[0]["channel"]), rr[0]["wiring"]
        fitted[ch] = {"sensor_name": name, "sensor_type": "thermistor", "measurement_channel": ch,
                      "sense_channel": ch + 10 if wiring == "FRES" else "", "model": "steinhart_hart",
                      "coefficient_0": repr(float(c[0])), "coefficient_1": repr(float(c[1])),
                      "coefficient_2": repr(float(c[2])), "rms_error_C": repr(rms), "max_abs_error_C": repr(mx),
                      "n_points": len(rr), "reference_min_C": min(T), "reference_max_C": max(T)}
    if len(chans) and not fitted:
        print("\nNothing fitted yet.")
        return 1
    print("\nWith only 3 points the fit passes through every point (error 0 says nothing); "
          "use 4+ to see real residuals.")
    if not a.write:
        print(f"Preview only. Add --write to update {a.cal}.")
        return 0

    old = list(csv.DictReader(a.cal.read_text(encoding="utf-8-sig").splitlines())) if a.cal.exists() else []
    out, done = [], set()
    for r in old:
        ch = int(r["measurement_channel"])
        if ch in fitted:
            out.append(fitted[ch])                             # replaces the old row (incl. old TC rows)
            done.add(ch)
        else:
            out.append(r)
    out += [fitted[ch] for ch in sorted(fitted) if ch not in done]
    with a.cal.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, CAL_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(out)
    print(f"Wrote {len(fitted)} channel(s) to {a.cal}. Check with: python -m daq3 check agilent --scans 3")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--station", type=Path, default=ROOT / "station.toml")
    ap.add_argument("--points", type=Path, default=ROOT / "calibration" / "thermistor_points.csv")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def ref_args(sp):
        sp.add_argument("--ref", type=float, help="reference thermometer °C (single reading)")
        sp.add_argument("--ref-start", type=float, help="reference °C at the start (capture asks if omitted)")
        sp.add_argument("--ref-end", type=float, help="reference °C at the end (the two are averaged); "
                        "capture asks for it after the scans")
        sp.add_argument("--label", help="point name (default: e.g. 15.01C_103522); reusing one replaces it")

    sp = sub.add_parser("capture", help="read the Agilent N times and save the averaged point")
    ref_args(sp)
    sp.add_argument("--scans", type=int, default=60)
    sp.add_argument("--interval", type=float, default=0.0, help="extra seconds between scans")
    sp = sub.add_parser("import", help="save a point from saved `daq3 check agilent` output")
    sp.add_argument("file", type=Path)
    ref_args(sp)
    sub.add_parser("points", help="table of the points captured so far")
    sp = sub.add_parser("fit", help="fit Steinhart-Hart per channel (preview; --write to save)")
    sp.add_argument("--write", action="store_true")
    sp.add_argument("--cal", type=Path, default=ROOT / "calibration" / "temperature_calibration.csv")
    sp.add_argument("--exclude", nargs="*", help="point ids to leave out")
    sp.add_argument("-v", "--verbose", action="store_true", help="show every point's fit error")
    a = ap.parse_args(argv)
    return {"capture": cmd_capture, "import": cmd_import, "points": cmd_points, "fit": cmd_fit}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
