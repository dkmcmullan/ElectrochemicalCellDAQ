import queue
import threading
import time

import pytest

from daq3.core.clock import FakeClock
from daq3.engine.context import Abort, Note
from daq3.engine.engine import Engine, StartRun, execute_run, load_everything, make_instruments
from daq3.store import reader


def fake_instruments(station_path, recipe_path, clock):
    cfg, recipe, therm, _, curves, _, _, _ = load_everything(station_path, recipe_path)
    return make_instruments(cfg, therm, curves, clock, fake=True)


def test_draft8_plan(station_path, draft8_recipe):
    *_, steps, p = load_everything(station_path, draft8_recipe)
    assert p.ok, p.problems
    assert len(steps) == 61
    first_half = next(r for r in p.rows if r.label == "First half")
    assert first_half.soc_A_after == pytest.approx(0.8 - 2700 / (0.6 * 0.2 * 96485.33212))
    assert p.charge == pytest.approx(0.0)


def test_plan_blocks_soc_overrun(tmp_path, station_path, quick_recipe):
    text = quick_recipe.read_text().replace("half_cycle_s = 600", "half_cycle_s = 7000")
    p_path = tmp_path / "long.toml"
    p_path.write_text(text)
    *_, p = load_everything(station_path, p_path)
    assert not p.ok and any("SOC" in x for x in p.problems)
    with pytest.raises(ValueError, match="Plan has problems"):
        execute_run(station_path, p_path, tmp_path / "runs", fake=True, clock=FakeClock(0))


def test_full_fake_run_completes_and_balances_charge(tmp_path, station_path, quick_recipe):
    folder, outcome = execute_run(station_path, quick_recipe, tmp_path / "runs", fake=True, clock=FakeClock(0))
    assert outcome == "COMPLETE"
    con = reader.open_ro(folder)
    steps = reader.steps(con)
    assert all(s["outcome"] == "done" for s in steps)
    returns = [s["result"] for s in steps if s["label"] == "Return"]
    assert all(abs(r["net_charge_C"]) < 0.01 for r in returns)
    eis = [s["result"] for s in steps if s["kind"] == "eis"]
    assert len(eis) == 4 and all(0.04 < r["hfr_ohm"] < 0.05 for r in eis)
    # mass-transport polarization falls with flow in the fake model: 8 then 12 mL/min
    assert eis[0]["r_pol_ohm"] > eis[2]["r_pol_ohm"]
    assert len(reader.eis_spectra(con)) == 4
    assert reader.status(con)["outcome"] == "COMPLETE"
    for f in ("samples.csv", "events.csv", "steps.csv", "eis.csv", "station.toml", "recipe.toml"):
        assert (folder / f).exists()


def test_reader_is_read_only(tmp_path, station_path, tiny_recipe):
    folder, _ = execute_run(station_path, tiny_recipe, tmp_path / "runs", fake=True, clock=FakeClock(0))
    con = reader.open_ro(folder)
    with pytest.raises(Exception, match="readonly"):
        con.execute("DELETE FROM samples")


def test_open_thermistor_faults_and_turns_everything_off(tmp_path, station_path, tiny_recipe):
    clock = FakeClock(0)
    pot, scanner, pumps, bench = fake_instruments(station_path, tiny_recipe, clock)

    real_start_cp = pot.start_cp
    def start_cp_then_break_sensor(*a, **k):
        real_start_cp(*a, **k)
        bench.faults["open:sideB_outlet"] = True
    pot.start_cp = start_cp_then_break_sensor

    folder, outcome = execute_run(station_path, tiny_recipe, tmp_path / "runs", fake=True, clock=clock,
                                  instruments=(pot, scanner, pumps, bench))
    assert outcome == "FAULT"
    assert not pot.running() and pumps.mA == (0.0, 0.0)
    con = reader.open_ro(folder)
    faults = [e for e in reader.events_since(con) if e["level"] == "FAULT"]
    assert any("sideB_outlet" in e["message"] for e in faults)
    failed = [s for s in reader.steps(con) if s["outcome"] == "Fault"]
    assert failed and failed[0]["label"] == "First half"


def test_voltage_limit_ends_run(tmp_path, station_path, tiny_recipe):
    clock = FakeClock(0)
    pot, scanner, pumps, bench = fake_instruments(station_path, tiny_recipe, clock)
    bench.R_OHM = 0.5                     # make 1 A exceed the 0.3 V limit
    folder, outcome = execute_run(station_path, tiny_recipe, tmp_path / "runs", fake=True, clock=clock,
                                  instruments=(pot, scanner, pumps, bench))
    assert outcome == "FAULT"
    con = reader.open_ro(folder)
    assert any("voltage limit" in e["message"] for e in reader.events_since(con))


def test_abort_and_note_through_the_command_queue(tmp_path, station_path, quick_recipe):
    commands = queue.Queue()
    clock = FakeClock(speed=2000)
    result = {}

    def run():
        result["out"] = execute_run(station_path, quick_recipe, tmp_path / "runs", fake=True,
                                    clock=clock, commands=commands)
    th = threading.Thread(target=run)
    th.start()
    time.sleep(0.5)
    commands.put(Note("re-tightened B outlet fitting"))
    time.sleep(0.2)
    commands.put(Abort())
    th.join(timeout=20)
    folder, outcome = result["out"]
    assert outcome == "ABORTED_BY_USER"
    con = reader.open_ro(folder)
    events = reader.events_since(con)
    assert any(e["level"] == "NOTE" and "fitting" in e["message"] for e in events)
    assert reader.status(con)["engine_state"] == "DONE"


def test_engine_thread_runs_a_recipe(tmp_path, station_path, tiny_recipe):
    eng = Engine()
    eng.start()
    eng.commands.put(StartRun(station_path, tiny_recipe, tmp_path / "runs", fake=True, speed=0))
    assert eng.finished.wait(timeout=30)
    assert eng.last_outcome == "COMPLETE" and eng.run_folder.exists()


def test_voltage_messages_show_both_readings(station_path):
    import math
    from daq3.core.config import THERMISTOR_NAMES, load_station
    from daq3.engine import safety
    lim = load_station(station_path).limits
    s = {f"T_{n}_C": 20.0 for n in THERMISTOR_NAMES}
    s.update(V_agilent_V=0.100, V_vsp_V=0.150, soc_A=math.nan, soc_B=math.nan, I_A=0.0, scan_s=1.0)
    faults, warnings = safety.check(s, lim, current_cmd=0.0, current_on_for_s=0.0, gap_s=0.0, sample_interval_s=5.0)
    msg = dict(warnings)["voltage_agreement"]
    assert "+50.0 mV" in msg and "Agilent +0.1000 V" in msg and "potentiostat +0.1500 V" in msg
    s["V_agilent_V"] = 0.5
    faults, _ = safety.check(s, lim, current_cmd=0.0, current_on_for_s=0.0, gap_s=0.0, sample_interval_s=5.0)
    assert any("Agilent +0.5000 V" in f and "potentiostat +0.1500 V" in f for f in faults)


# ---- 500 mA ceiling without the booster range

def _station_with_range(tmp_path, station_path, i_range):
    """A copy of the fixture bench (station + calibrations) with another VSP-300 I range."""
    import shutil
    bench = tmp_path / "bench"
    shutil.copytree(station_path.parent, bench)
    s = bench / "station.toml"
    s.write_text(s.read_text().replace('vsp300_i_range = "booster"', f'vsp300_i_range = "{i_range}"'))
    return s


def _recipe_at(tmp_path, quick_recipe, density):
    r = tmp_path / "r.toml"
    r.write_text(quick_recipe.read_text().replace("current_density_mA_cm2 = 15.625",
                                                  f"current_density_mA_cm2 = {density}"))
    return r


def test_current_range_problem_only_spares_the_booster():
    from daq3.core.config import current_range_problem
    assert current_range_problem("booster", 5.0) is None
    for rng in ("1A", "100mA", "10mA"):
        assert current_range_problem(rng, 0.5) is None
        assert current_range_problem(rng, -0.5) is None
        assert "booster" in current_range_problem(rng, 0.501)
        assert "booster" in current_range_problem(rng, -0.6)


@pytest.mark.parametrize("i_range, density, blocked", [
    ("1A", 7.8125, False),      # 0.500 A at 64 cm² is allowed
    ("1A", 7.9, True),          # 0.506 A is not
    ("booster", 15.625, False),  # 1 A with the booster
])
def test_plan_blocks_over_500_mA_without_booster(tmp_path, station_path, quick_recipe, i_range, density, blocked):
    s = _station_with_range(tmp_path, station_path, i_range)
    r = _recipe_at(tmp_path, quick_recipe, density)
    *_, p = load_everything(s, r)
    hit = [x for x in p.problems if "booster" in x]
    assert bool(hit) == blocked, p.problems
    if blocked:
        with pytest.raises(ValueError, match="Plan has problems"):
            execute_run(s, r, tmp_path / "runs", fake=True, clock=FakeClock(0))


def test_sweep_table_column_over_500_mA_is_blocked(tmp_path, station_path, quick_recipe):
    """One high-current column in a per-step density list is enough to block Start."""
    s = _station_with_range(tmp_path, station_path, "1A")
    r = _recipe_at(tmp_path, quick_recipe, "[5.0, 10.0]")        # 0.32 A, then 0.64 A at 64 cm²
    *_, p = load_everything(s, r)
    assert not p.ok
    assert any("640 mA" in x and "booster" in x for x in p.problems), p.problems


def test_driver_refuses_cp_over_500_mA_without_booster():
    from daq3.drivers.biologic_vsp300 import VSP300
    v = VSP300("USB0", 1, "/nowhere", FakeClock(0), i_range="1A")
    with pytest.raises(ValueError, match="booster"):
        v.start_cp(0.6, 10, -0.3, 1.5)


def test_check_vsp_refuses_cp_over_500_mA_without_booster(tmp_path, station_path, capsys):
    from daq3.apps.cli import main
    rc = main(["check", "vsp", "--station", str(station_path), "--i-range", "1A", "--cp-A", "0.6"])
    assert rc == 1
    assert "REFUSED" in capsys.readouterr().out
