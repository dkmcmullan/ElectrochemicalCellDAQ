"""Stage 2: report, comparison and v2 import."""
import csv
import json
import math
from datetime import datetime, timedelta, timezone

import pytest

from daq3.apps.import_v2 import import_v2
from daq3.apps.report import build_report, compare_runs
from daq3.core.clock import FakeClock
from daq3.core.config import THERMISTOR_NAMES
from daq3.engine.engine import execute_run
from daq3.store import reader


@pytest.fixture(scope="module")
def fake_run(tmp_path_factory, ):
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    folder, outcome = execute_run(root / "station.toml", root / "recipes" / "quick_check.toml",
                                  tmp_path_factory.mktemp("runs"), fake=True, clock=FakeClock(0))
    assert outcome == "COMPLETE"
    return folder


def test_report_on_fake_run(fake_run):
    out = build_report(fake_run)
    for name in ("overview.png", "pulses_dT.png", "pulses_abs_A.png", "pulses_abs_B.png",
                 "eis_nyquist.png", "eis_trends.png", "pulses.csv", "eis_fits.csv", "summary.md"):
        assert (out / name).exists(), name
    rows = list(csv.DictReader((out / "pulses.csv").open()))
    assert len(rows) == 4                                   # two flows x (first half + return)
    assert {float(r["current_A"]) for r in rows} == {-1.0, 1.0}
    eis = list(csv.DictReader((out / "eis_fits.csv").open()))
    assert len(eis) == 4 and all(r["fit_ok"] == "True" for r in eis)
    # the fit recovers the fake cell's charge-transfer resistance
    assert all(abs(float(r["fit_Rct"]) - 0.02) < 0.001 for r in eis)
    # mass transport falls with flow (8 -> 12 mL/min)
    assert float(eis[0]["fit_Rmt"]) > float(eis[2]["fit_Rmt"])


def test_report_does_not_touch_the_database(fake_run):
    before = (fake_run / "run.db").read_bytes()
    build_report(fake_run)
    assert (fake_run / "run.db").read_bytes() == before


def test_compare_pairs_pulses(fake_run, tmp_path):
    out = compare_runs(fake_run, fake_run, tmp_path / "cmp")
    rows = list(csv.DictReader((out / "compare_pulses.csv").open()))
    assert len(rows) == 4 and (out / "compare_pulses.png").exists()
    assert rows[0]["A_run_plateau_dT_A_K"] == rows[0]["B_run_plateau_dT_A_K"]


# --------------------------------------------------------------------------- v2 import

def _write_v2_run(folder):
    """A tiny synthetic simpleLoopV2 run: equilibrate, -1 A for 10 min, rest. 5 s scans."""
    folder.mkdir()
    t0 = datetime(2026, 11, 20, 12, 0, tzinfo=timezone(timedelta(hours=-5)))
    run_id = "SYNTH_v2_run"
    states = [(0, "OP_PASSIVE", 1), (50, "FLOW_CHANGE", 2), (50, "EQUILIBRATE", 3),
              (1250, "FIRST", 4), (1850, "INTER_HALF_REST", 5)]
    end = 3050

    def state_at(t):
        return [s for s in states if s[0] <= t][-1]

    rows = []
    q = 0.0
    for k in range(0, end, 5):
        t = float(k)
        on = 1250 <= t < 1850
        i = -1.0 if on else 0.0
        if on:
            q += -1.0 * 5
        dA = -0.12 * (1 - math.exp(-(t - 1250) / 300)) if on else (
            -0.12 * math.exp(-(t - 1850) / 300) if t >= 1850 else 0.0)
        temps = {n: 24.0 for n in THERMISTOR_NAMES}
        temps["sideA_outlet"] += dA
        temps["sideB_outlet"] += dA
        st = state_at(t)
        r = {"test_name": "synthetic v2", "run_id": run_id,
             "timestamp": (t0 + timedelta(seconds=t)).isoformat(timespec="milliseconds"),
             "elapsed_s": t, "segment_id": st[2], "state": st[1], "current_A": i, "source_voltage_V": "",
             "cell_voltage_V": 0.01 + (-0.15 if on else 0.0), "commanded_current_A": i,
             "total_charge_C": q, "soc_A": 0.8, "soc_B": 0.8, "flow_ml_min": 8, "scan_duration_s": 1.2,
             "dT_sideA_K": temps["sideA_outlet"] - temps["sideA_inlet"],
             "dT_sideB_K": temps["sideB_outlet"] - temps["sideB_inlet"]}
        for n in THERMISTOR_NAMES:
            r[f"R_{n}"] = 10000.0
            r[f"T_{n}_C"] = temps[n]
        rows.append(r)
    with (folder / "raw.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

    def ev(t, kind, **kw):
        return {"timestamp": (t0 + timedelta(seconds=t)).isoformat(), "kind": kind, "test_name": "synthetic v2",
                "run_id": run_id, **kw}
    events = [ev(0, "configuration", settings={"area_cm2": 64.0})]
    events += [ev(t, "state", state=s, segment=seg) for t, s, seg in states]
    events += [ev(50, "flow_command", nominal_ml_min=8),
               ev(1250, "thermal_settle_result", equilibrium_achieved=True, actual_wait_s=1200,
                  delta_T={"sideA": 0.0, "sideB": 0.0}),
               ev(1250, "current_command", requested_A=-1.0, after_s=1250.0, charge_C=0.0),
               ev(1850, "current_command", requested_A=0, after_s=1850.0, charge_C=-600.0),
               ev(1850, "half_cycle_end", state="FIRST", reason="time_guard", charge_C=-600.0, duration_s=600.0),
               ev(1900, "warning", message="synthetic warning"),
               ev(end, "run_end", status="COMPLETE")]
    (folder / "run_record.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")


def test_import_v2_and_report(tmp_path):
    v2 = tmp_path / "v2run"
    _write_v2_run(v2)
    before = (v2 / "raw.csv").read_bytes()
    folder = import_v2(v2, tmp_path / "runs")
    assert (v2 / "raw.csv").read_bytes() == before          # v2 files untouched
    con = reader.open_ro(folder)
    assert reader.status(con)["outcome"] == "COMPLETE"
    assert reader.meta(con)["mode"] == "IMPORTED_V2"
    steps = {s["idx"]: s for s in reader.steps(con)}
    assert steps[4]["kind"] == "constant_current" and steps[4]["params"]["current_A"] == -1.0
    assert steps[3]["result"]["stable"] is True
    assert any(e["message"] == "synthetic warning" and e["level"] == "WARN" for e in reader.events_since(con))
    out = build_report(folder)
    rows = list(csv.DictReader((out / "pulses.csv").open()))
    assert len(rows) == 1
    # plateau of the synthetic exponential (tau 300 s, 600 s pulse): -0.12 * (1 - e^-2) at the end
    assert float(rows[0]["plateau_dT_A_K"]) == pytest.approx(-0.12 * (1 - math.exp(-2)), abs=0.01)
    # 63 % of that plateau: 1 - e^(-t/300) = 0.632 * (1 - e^-2)  ->  t = 238 s
    assert float(rows[0]["t63_A_s"]) == pytest.approx(-300 * math.log(1 - 0.632 * (1 - math.exp(-2))), abs=25)
    assert "no EIS" in (out / "summary.md").read_text()
