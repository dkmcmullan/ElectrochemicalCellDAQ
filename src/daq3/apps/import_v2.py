"""Convert a simpleLoopV2 run folder (raw.csv + run_record.jsonl) into a v3 run folder.

    python -m daq3 import-v2 path/to/v2_run_folder --out runs

The v2 files are read, never changed. The new folder gets a run.db in the v3
schema, so the report, viewer and notebooks work on old runs too.

Column notes for imported runs:
  V_vsp_V  holds the Keithley 2450 SOURCE voltage (includes lead drop), not a VSP reading.
  V_agilent_V, temperatures, charge and SOC are v2's own values, unchanged.
  Flow is v2's nominal flow on both sides (v2 pumps were manual or AO-driven).
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
from datetime import datetime
from pathlib import Path

from daq3.core.config import THERMISTOR_NAMES
from daq3.store.writer import RunStore

# v2 state -> (v3 step kind, label)
STATE_MAP = {
    "OP_PASSIVE": ("preflight", "Preflight checks"),
    "PRE_PUMP_SOAK": ("hold", "Pump-off soak"),
    "PUMP_STARTUP": ("hold", "Pump startup"),
    "FLOW_CHANGE": ("set_flow", "Flow change"),
    "EQUILIBRATE": ("equilibrate", "Equilibrate"),
    "POST_ASR_RECOVERY": ("equilibrate", "Post-ASR recovery"),
    "INTER_HALF_REST": ("equilibrate", "Inter-half rest"),
    "FIRST": ("constant_current", "First half"),
    "RETURN": ("constant_current", "Return"),
    "ASR_OCV_PRE": ("ocv_rest", "DC ASR: OCV before"),
    "ASR_OCV_BETWEEN": ("ocv_rest", "DC ASR: OCV between"),
    "ASR_OCV_POST": ("ocv_rest", "DC ASR: OCV after"),
    "ASR_FIRST": ("constant_current", "DC ASR probe 1"),
    "ASR_RETURN": ("constant_current", "DC ASR probe 2"),
    "ASR_BALANCE": ("constant_current", "DC ASR balance"),
    "FINAL_REST": ("hold", "Final rest"),
}


def _f(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else math.nan
    except (TypeError, ValueError):
        return math.nan


def _unix(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


def import_v2(v2_folder: Path, out_dir: Path) -> Path:
    v2_folder = Path(v2_folder)
    raw_path, rec_path = v2_folder / "raw.csv", v2_folder / "run_record.jsonl"
    rows = list(csv.DictReader(raw_path.read_text(encoding="utf-8-sig").splitlines()))
    events = [json.loads(line) for line in rec_path.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
    if not rows or not events:
        raise ValueError("raw.csv or run_record.jsonl is empty")
    run_id = rows[0]["run_id"]
    t0_unix = _unix(rows[0]["timestamp"]) - _f(rows[0]["elapsed_s"])
    settings = next((e.get("settings", {}) for e in events if e["kind"] == "configuration"), {})
    area = _f(settings.get("area_cm2", 64.0))

    folder = Path(out_dir) / f"V2_{run_id}"
    store = RunStore(folder, synchronous="NORMAL")

    # ---- steps from v2 state segments
    state_events = [e for e in events if e["kind"] == "state"]
    end_event = next((e for e in events if e["kind"] == "run_end"), None)
    t_end = (_unix(end_event["timestamp"]) - t0_unix) if end_event else _f(rows[-1]["elapsed_s"])
    steps = []
    for k, e in enumerate(state_events):
        kind, label = STATE_MAP.get(e["state"], ("other", e["state"].title()))
        seg = e["segment"]
        start = _unix(e["timestamp"]) - t0_unix
        end = (_unix(state_events[k + 1]["timestamp"]) - t0_unix) if k + 1 < len(state_events) else t_end
        seg_events = [x for x in events if start - 0.5 <= _unix(x["timestamp"]) - t0_unix <= end + 0.5]
        params, result = {"v2_state": e["state"]}, {}
        if kind == "constant_current":
            on = [x for x in seg_events if x["kind"] == "current_command" and x.get("requested_A")]
            off = [x for x in seg_events if x["kind"] == "current_command" and not x.get("requested_A")
                   and on and x["after_s"] > on[0]["after_s"]]
            if on:
                params["current_A"] = on[0]["requested_A"]
                start = on[0]["after_s"]
                end = off[0]["after_s"] if off else end
            hce = next((x for x in seg_events if x["kind"] == "half_cycle_end"
                        and x.get("state") == e["state"]), None)
            if hce:
                result = {"net_charge_C": hce["charge_C"], "duration_s": hce["duration_s"],
                          "stop_reason": hce["reason"]}
            elif off:
                result = {"net_charge_C": off[0]["charge_C"], "duration_s": end - start,
                          "stop_reason": "run ended"}
        elif kind == "equilibrate":
            ts = next((x for x in seg_events if x["kind"] == "thermal_settle_result"), None)
            bl = next((x for x in seg_events if x["kind"] == "baseline"), None)
            if ts:
                result = {"stable": ts["equilibrium_achieved"], "wait_s": ts["actual_wait_s"],
                          "baseline_dT": {"dT_A_K": ts["delta_T"]["sideA"], "dT_B_K": ts["delta_T"]["sideB"]}
                          if ts.get("delta_T") else None,
                          "baseline_updated": bl is not None}
        elif e["state"] == "ASR_OCV_POST":
            asr = next((x for x in events if x["kind"] in ("ASR", "ASR_rejected")
                        and abs(_unix(x["timestamp"]) - t0_unix - end) < 5), None)
            if asr:
                result = {"dc_asr_ohm_cm2": asr.get("asr_ohm_cm2"), "dc_asr_method": asr.get("method"),
                          "dwell_s": asr.get("dwell_s"), "warnings": asr.get("warnings")}
        if e["state"] == "FLOW_CHANGE":
            fc = next((x for x in seg_events if x["kind"] == "flow_command"), None)
            if fc:
                label = f"Flow {fc['nominal_ml_min']:g} mL/min"
                params["nominal_ml_min"] = fc["nominal_ml_min"]
        steps.append(dict(idx=seg, kind=kind, label=label, params=params, est_min_s=end - start,
                          est_max_s=end - start, start=start, end=end, result=result))
    store.write_plan(steps)
    for s in steps:
        store.step_started(s["idx"], t0_unix + s["start"], s["start"])
        store.step_finished(s["idx"], t0_unix + s["end"], s["end"], "done", s["result"])
    kinds = {s["idx"]: s["kind"] for s in steps}

    # ---- samples
    def sample(r):
        seg = int(_f(r["segment_id"])) if math.isfinite(_f(r["segment_id"])) else None
        out = {"t_unix": _unix(r["timestamp"]), "t_run_s": _f(r["elapsed_s"]), "step_idx": seg,
               "step_kind": kinds.get(seg, ""),
               "dT_A_K": _f(r["dT_sideA_K"]), "dT_B_K": _f(r["dT_sideB_K"]),
               "V_agilent_V": _f(r["cell_voltage_V"]), "V_vsp_V": _f(r["source_voltage_V"]),
               "I_A": _f(r["current_A"]), "I_cmd_A": _f(r["commanded_current_A"]),
               "technique": "CP" if _f(r["commanded_current_A"]) else "OCV",
               "Q_C": _f(r["total_charge_C"]), "soc_A": _f(r["soc_A"]), "soc_B": _f(r["soc_B"]),
               "flow_A_ml_min": _f(r["flow_ml_min"]), "flow_B_ml_min": _f(r["flow_ml_min"]),
               "pump_A_mA": math.nan, "pump_B_mA": math.nan, "scan_s": _f(r["scan_duration_s"])}
        for n in THERMISTOR_NAMES:
            out[f"R_{n}_ohm"] = _f(r[f"R_{n}"])
            out[f"T_{n}_C"] = _f(r[f"T_{n}_C"])
        return out
    store.write_samples(sample(r) for r in rows)

    # ---- events (checkpoints dropped; everything else kept with its original fields)
    level_of = {"warning": "WARN", "fatal": "FAULT"}
    for e in events:
        if e["kind"] in ("checkpoint", "configuration"):
            continue
        level = level_of.get(e["kind"], "WARN" if e.get("level") == "WARN" else "INFO")
        msg = e.get("message") or e.get("error") or e.get("state") or e["kind"]
        details = {k: v for k, v in e.items() if k not in ("timestamp", "test_name", "run_id", "message")}
        t = _unix(e["timestamp"])
        store.event(t, t - t0_unix, None, level, e["kind"], str(msg), details)

    outcome = end_event.get("status", "UNKNOWN") if end_event else "UNKNOWN"
    if outcome == "ABORTED":
        outcome = "ABORTED_BY_USER" if any(e["kind"] == "fatal" and "KeyboardInterrupt" in e.get("error", "")
                                           for e in events) else "FAULT"
    store.write_meta({
        "run_id": folder.name, "name": rows[0]["test_name"], "mode": "IMPORTED_V2", "v2_run_id": run_id,
        "area_cm2": area, "v2_settings": settings,
        "raw_csv_sha256": hashlib.sha256(raw_path.read_bytes()).hexdigest(),
        "run_record_sha256": hashlib.sha256(rec_path.read_bytes()).hexdigest(),
        "started_local": rows[0]["timestamp"],
        "notes": "Imported from simpleLoopV2. V_vsp_V = Keithley 2450 source voltage (includes lead drop).",
    })
    store.set_status(engine_state="DONE", outcome=outcome, t_run_s=t_end, heartbeat_unix=t0_unix + t_end,
                     warning_count=sum(1 for e in events if e["kind"] == "warning"))
    store.close()
    return folder
