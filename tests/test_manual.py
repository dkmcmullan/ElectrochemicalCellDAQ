"""Stage 3b: manual sessions in the engine."""
import queue
import threading
import time

import pytest

from daq3.core.clock import FakeClock
from daq3.engine.context import Abort, EndManual, ManualAction, Note
from daq3.engine.engine import execute_manual
from daq3.store import reader


def run_session(station_path, quick_recipe, tmp_path, actions, initial_charge_C=0.0, speed=2000):
    """Start a session in a thread, send actions (with pauses), return (folder, outcome)."""
    commands = queue.Queue()
    out = {}

    def target():
        out["r"] = execute_manual(station_path, None, tmp_path / "runs", fake=True, clock=FakeClock(speed),
                                  commands=commands, recipe_text=quick_recipe.read_text(),
                                  initial_charge_C=initial_charge_C)
    th = threading.Thread(target=target)
    th.start()
    time.sleep(0.3)
    for a, wait in actions:
        commands.put(a)
        time.sleep(wait)
    th.join(timeout=60)
    assert not th.is_alive(), "session did not end"
    return out["r"]


def steps_of(folder):
    return reader.steps(reader.open_ro(folder))


def test_manual_actions_run_as_logged_steps(station_path, quick_recipe, tmp_path):
    folder, outcome = run_session(station_path, quick_recipe, tmp_path, [
        (ManualAction("set_flow", {"A_ml_min": 8, "B_ml_min": 8}), 0.2),
        (ManualAction("apply_current", {"current_A": -0.5, "duration_s": 120}), 0.6),
        (ManualAction("return_charge", {"current_A": 0.5}), 0.6),
        (ManualAction("set_pump_mA", {"A_mA": 5.0, "B_mA": 5.0}), 0.2),
        (Note("calibration point 1"), 0.2),
        (EndManual(), 0.1),
    ])
    assert outcome == "COMPLETE"
    assert folder.name.startswith("SIM_MANUAL_")
    steps = steps_of(folder)
    assert [s["kind"] for s in steps] == ["set_flow", "constant_current", "constant_current", "set_pump_mA"]
    assert all(s["outcome"] == "done" for s in steps)
    assert steps[1]["result"]["charge_C"] == pytest.approx(-60.0, abs=0.01)
    assert abs(steps[2]["result"]["net_charge_C"]) < 1.0
    con = reader.open_ro(folder)
    assert reader.meta(con)["mode"] == "SIMULATION_MANUAL"
    assert any(e["level"] == "NOTE" for e in reader.events_since(con))
    # the session kept scanning while idle
    assert con.execute("SELECT COUNT(*) FROM samples WHERE step_kind = 'manual'").fetchone()[0] > 5


def test_return_charge_uses_the_starting_charge(station_path, quick_recipe, tmp_path):
    # (with the pumps off, the fake cell is mass-transport limited and 1 A hits the voltage limit,
    # just as a real one would: so start the flow first)
    folder, outcome = run_session(station_path, quick_recipe, tmp_path, [
        (ManualAction("set_flow", {"A_ml_min": 8, "B_ml_min": 8}), 0.2),
        (ManualAction("return_charge", {"current_A": 1.0, "tolerance_C": 0.5}), 0.8),
        (EndManual(), 0.1),
    ], initial_charge_C=-150.0)
    assert outcome == "COMPLETE"
    _, step = steps_of(folder)
    assert step["params"]["current_A"] == 1.0                       # sign chosen to undo the -150 C
    assert abs(step["result"]["net_charge_C"]) < 0.5


def test_unsafe_requests_are_refused_not_run(station_path, quick_recipe, tmp_path):
    folder, outcome = run_session(station_path, quick_recipe, tmp_path, [
        (ManualAction("apply_current", {"current_A": 5.0, "duration_s": 10}), 0.2),      # above max current
        (ManualAction("apply_current", {"current_A": -1.0, "duration_s": 20000}), 0.2),  # SOC limit
        (ManualAction("set_pump_mA", {"A_mA": 25.0, "B_mA": 5.0}), 0.2),                 # outside 4-20 mA
        (ManualAction("return_charge", {"current_A": 0.5}), 0.2),                        # nothing to return
        (EndManual(), 0.1),
    ])
    con = reader.open_ro(folder)
    refused = [e for e in reader.events_since(con) if e["kind"] == "manual_refused"]
    assert len(refused) == 4
    assert outcome == "COMPLETE"                                    # refusals don't end the session
    assert not [s for s in steps_of(folder) if s["kind"] == "constant_current"]


def test_abort_ends_a_manual_session(station_path, quick_recipe, tmp_path):
    folder, outcome = run_session(station_path, quick_recipe, tmp_path, [
        (ManualAction("apply_current", {"current_A": -0.2, "duration_s": 3000}), 0.3),
        (Abort(), 0.1),
    ], speed=200)
    assert outcome == "ABORTED_BY_USER"
    con = reader.open_ro(folder)
    assert reader.status(con)["engine_state"] == "DONE"


def test_manual_current_over_500_mA_needs_booster(station_path, quick_recipe, tmp_path):
    import shutil
    bench = tmp_path / "bench"
    shutil.copytree(station_path.parent, bench)
    st = bench / "station.toml"
    st.write_text(st.read_text().replace('vsp300_i_range = "booster"', 'vsp300_i_range = "1A"'))
    folder, outcome = run_session(st, quick_recipe, tmp_path, [
        (ManualAction("apply_current", {"current_A": -0.6, "duration_s": 10}), 0.2),
        (ManualAction("apply_current", {"current_A": 0.5, "duration_s": 5}), 0.5),    # at the limit: runs
        (EndManual(), 0.1),
    ])
    con = reader.open_ro(folder)
    refused = [e for e in reader.events_since(con) if e["kind"] == "manual_refused"]
    assert len(refused) == 1 and "booster" in refused[0]["message"]
    assert outcome == "COMPLETE"
    assert len([s for s in steps_of(folder) if s["kind"] == "constant_current"]) == 1
