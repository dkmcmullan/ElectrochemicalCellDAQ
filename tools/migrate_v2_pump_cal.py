"""One-time conversion of the v2 pump calibration (AO volts) to v3 (4-20 mA).

    python tools/migrate_v2_pump_cal.py calibration/v2_pump_calibration.csv calibration/pump_calibration_mA.csv

v2 recorded each pump's DISPLAY reading against the analog command it sent:
  Pump B (CURRENT_SHUNT across its measured input resistance): the pump saw
      I = V / R, so mA = 1000 * V / R. Exact.
  Pump A (VOLTAGE, 0-10 V input): moving to the 4-20 mA input. Assumes the
      pump maps both inputs to the same linear % speed: mA = 4 + 16 * V / 10.
      Marked 'provisional' until pump A is recalibrated on current input.

Only zero-current rows are used (the +/-1 A polarity rows are dropped), and
repeated readings at one command are averaged, as v2 did.
"""
import csv
import hashlib
import statistics
import sys
from pathlib import Path


def convert(src: Path, dst: Path) -> list[dict]:
    raw = src.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    rows = [r for r in csv.DictReader(raw.decode("utf-8-sig").splitlines()) if r["condition"] == "zero"]
    out = []
    for pump in ("A", "B"):
        rr = [r for r in rows if r["pump"] == pump]
        modes = {r["mode"] for r in rr}
        if len(modes) != 1:
            raise ValueError(f"pump {pump}: mixed signal modes {modes}")
        mode = modes.pop()
        by_v: dict[float, list[float]] = {}
        for r in rr:
            by_v.setdefault(float(r["command_V"]), []).append(float(r["flow_ml_min"]))
        for v in sorted(by_v):
            if mode == "CURRENT_SHUNT":
                ohm = float(rr[0]["resistance_ohm"])
                mA, status, how = 1000 * v / ohm, "exact", f"mA = 1000*V/{ohm:g} ohm (same current the pump saw in v2)"
            elif mode == "VOLTAGE":
                mA, status, how = 4 + 16 * v / 10, "provisional", "mA = 4 + 16*V/10 (assumes same linear % speed on current input)"
            else:
                raise ValueError(f"pump {pump}: unknown mode {mode}")
            out.append({
                "pump": pump, "mA": f"{mA:.6f}",
                "flow_ml_min_display": f"{statistics.mean(by_v[v]):.4f}",
                "n_readings": len(by_v[v]), "status": status, "conversion": how,
                "source_file": src.name, "source_sha256": sha, "source_command_V": f"{v:.9g}",
                "source_mode": mode,
            })
    with dst.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(out[0]))
        w.writeheader()
        w.writerows(out)
    return out


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    for row in convert(Path(sys.argv[1]), Path(sys.argv[2])):
        print(f"{row['pump']}  {float(row['mA']):7.3f} mA  {float(row['flow_ml_min_display']):6.2f} mL/min  {row['status']}")
