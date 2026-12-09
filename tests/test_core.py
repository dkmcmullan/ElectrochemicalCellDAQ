import hashlib
import math

import pytest

from daq3.core.config import ConfigError, load_recipe, load_station
from daq3.core.eis import frequencies, hfr_from_spectrum, low_freq_resistance
from daq3.core.electrochem import ChargeCounter, capacity_C
from daq3.core.measurements import EisPoint, PotPoint
from daq3.core.pumps import flow_to_mA, load_pump_calibration, mA_to_flow
from daq3.core.stats import stable, trend
from daq3.core.thermistor import load_thermistor_calibration, resistance_for_temperature, steinhart_hart

V2_THERMISTOR_SHA = "4dd6b3c2a9c13d1aa7dfb470b058da74cfe28f787a6024e3ad374b9bef51ffd0"


def test_thermistor_file_is_byte_identical_to_v2(root, bench):
    raw = (bench / "calibration" / "temperature_calibration.csv").read_bytes()
    assert hashlib.sha256(raw).hexdigest() == V2_THERMISTOR_SHA


def test_thermistor_round_trip(station_path):
    cfg = load_station(station_path)
    cals, _ = load_thermistor_calibration(cfg.thermistor_calibration, cfg.agilent.slot, cfg.agilent.thermistors)
    assert cals["sideA_inlet"].channel == 201 and cals["sideA_inlet"].sense_channel == 211
    for t in (10.0, 22.5, 29.9):
        r = resistance_for_temperature(cals["ambient"], t)
        assert steinhart_hart(cals["ambient"], r) == pytest.approx(t, abs=1e-6)
    assert math.isnan(steinhart_hart(cals["ambient"], 9.9e37))     # Agilent overload


def test_pump_conversion_matches_v2(station_path):
    cfg = load_station(station_path)
    curves, _ = load_pump_calibration(cfg.pump_calibration)
    assert curves["A"].status == "provisional" and curves["B"].status == "exact"
    # v2: pump B 1.184761905 V across 248.8 ohm read 5.26/5.89 mL/min (mean 5.575)
    b = curves["B"].points[0]
    assert b[1] == pytest.approx(1000 * 1.184761905 / 248.8, rel=1e-6)
    assert b[0] == pytest.approx(5.575, abs=1e-3)
    kw = dict(stop_mA=0.0, max_mA=20.0, full_scale_ml_min=105.0)
    assert flow_to_mA(curves["A"], 0, **kw).mA == 0.0
    c = flow_to_mA(curves["A"], 8.0, **kw)
    assert mA_to_flow(curves["A"], c.mA) == pytest.approx(8.0) and not c.extrapolated
    assert flow_to_mA(curves["A"], 20.0, **kw).extrapolated
    with pytest.raises(ValueError):
        flow_to_mA(curves["A"], 200.0, **kw)


def test_charge_counter_never_integrates_across_techniques():
    cc = ChargeCounter()
    cc.add([PotPoint(0, 0, 1.0, 1, "CP"), PotPoint(10, 0, 1.0, 1, "CP")])
    cc.add([PotPoint(15, 0, 0.0, 2, "OCV"), PotPoint(20, 0, 0.0, 2, "OCV")])
    assert cc.charge_C == pytest.approx(10.0)


def test_capacity():
    from daq3.core.config import Electrolyte
    assert capacity_C(Electrolyte(0.6, 200.0, 1, 0.8)) == pytest.approx(0.6 * 0.2 * 96485.33212)


def test_trend_and_stable():
    t = [i * 5.0 for i in range(121)]
    rows = [{"t_run_s": x, "y": 20 + 0.01 * x / 60} for x in t]     # 0.01 K/min
    slope, noise = trend(t, [r["y"] for r in rows])
    assert slope == pytest.approx(0.01) and noise < 1e-9
    ok, reason = stable(rows, [("y", 0.005)], window_s=600, noise_limit=0.01, max_gap_s=10)
    assert not ok and "slope" in reason
    ok, _ = stable(rows, [("y", 0.02)], window_s=600, noise_limit=0.01, max_gap_s=10)
    assert ok


def test_hfr_interpolates_the_zero_crossing():
    spec = [EisPoint(1e5, 0.050, +0.002), EisPoint(1e4, 0.046, -0.002), EisPoint(0.1, 0.12, -0.001)]
    hfr, crossed = hfr_from_spectrum(spec)
    assert crossed and hfr == pytest.approx(0.048)
    assert low_freq_resistance(spec) == 0.12
    f = frequencies(1e5, 0.1, 6)
    assert f[0] == pytest.approx(1e5) and f[-1] == pytest.approx(0.1) and len(f) == 37


def test_bad_config_is_rejected(tmp_path, quick_recipe):
    bad = quick_recipe.read_text().replace('eis = "each_cycle"', 'eis = "sometimes"')
    p = tmp_path / "bad.toml"
    p.write_text(bad)
    with pytest.raises(ConfigError, match="eis"):
        load_recipe(p)


def test_config_is_frozen(station_path):
    cfg = load_station(station_path)
    with pytest.raises(Exception):
        cfg.limits.max_current_A = 5.0
    with pytest.raises(TypeError):
        cfg.agilent.thermistors["ambient"] = 9


def test_warburg_term_does_not_overflow():
    """Large tau at high frequency used to overflow np.tanh on Windows numpy builds."""
    import warnings
    import numpy as np
    from daq3.core.eis_fit import _tanh, model
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        z = model([0.04, 1e-8, 0.02, 0.5, 0.9, 0.05, 1e4], np.array([1e5, 1e3, 0.1]))
        assert np.all(np.isfinite(z))
        s = np.array([0.5 + 0.5j, 1e5 + 1e5j])
        assert np.allclose(_tanh(s), [np.tanh(0.5 + 0.5j), 1.0])


def test_update_toml_keeps_comments(quick_recipe):
    import tomllib
    from daq3.core.config import parse_recipe, update_toml
    text = quick_recipe.read_text()
    assert update_toml(text, tomllib.loads(text)) == text            # no edits -> identical file
    d = tomllib.loads(text)
    d["sequence"]["half_cycle_s"] = 900
    out = update_toml(text, d)
    assert "half_cycle_s = 900" in out and out.startswith("# Short recipe")
    assert parse_recipe(out).sequence.half_cycle_s == 900


def test_write_pump_calibration(tmp_path):
    from daq3.core.pumps import write_pump_calibration
    readings = [("A", 5.0, 6.0), ("A", 5.0, 6.2), ("A", 6.0, 12.0), ("B", 5.0, 7.0), ("B", 6.0, 14.0)]
    curves = write_pump_calibration(tmp_path / "cal.csv", readings, "SIM_MANUAL_x")
    assert curves["A"].status == "measured" and curves["A"].points[0] == (6.1, 5.0)
    with pytest.raises(ValueError, match="doesn't increase"):
        write_pump_calibration(tmp_path / "bad.csv", readings + [("B", 7.0, 10.0)], "x")
    assert not (tmp_path / "bad.csv").exists()


def test_side_b_flows(tmp_path, quick_recipe, station_path):
    from daq3.engine.steps import SetFlow
    from daq3.engine.templates import build_steps
    text = quick_recipe.read_text()
    assert load_recipe(quick_recipe).setup.flow_pairs() == ((8.0, 8.0), (12.0, 12.0))   # [] = same as side A
    p = tmp_path / "split.toml"
    p.write_text(text.replace("flows_ml_min = [8, 12]", "flows_ml_min = [15, 10]")
                     .replace("flows_B_ml_min = []", "flows_B_ml_min = [6, 4]"))
    r = load_recipe(p)
    assert r.setup.flow_pairs() == ((15.0, 6.0), (10.0, 4.0))
    flows = [(s.a, s.b) for s in build_steps(r, load_station(station_path)) if isinstance(s, SetFlow)]
    assert (15.0, 6.0) in flows and (10.0, 4.0) in flows
    p.write_text(text.replace("flows_B_ml_min = []", "flows_B_ml_min = [6, 4, 2]"))
    with pytest.raises(ConfigError, match="flows_B_ml_min"):
        load_recipe(p)


def test_sweep_table_sets_current_per_column(tmp_path, quick_recipe, station_path):
    from daq3.engine.steps import ConstantCurrent, SetFlow
    from daq3.engine.templates import build_steps
    text = quick_recipe.read_text()
    r = load_recipe(quick_recipe)                        # a single number applies to every column
    assert r.setup.sweep() == ((8.0, 8.0, 15.625, None), (12.0, 12.0, 15.625, None))
    p = tmp_path / "matrix.toml"
    p.write_text(text.replace("flows_ml_min = [8, 12]", "flows_ml_min = [15, 10, 10]")
                     .replace("flows_B_ml_min = []", "flows_B_ml_min = [6, 4, 4]")
                     .replace("current_density_mA_cm2 = 15.625", "current_density_mA_cm2 = [5, 5, 10]\n"
                                                                  "half_cycles_s = [0, 0, 120]"))
    r = load_recipe(p)
    assert r.setup.sweep() == ((15.0, 6.0, 5.0, None), (10.0, 4.0, 5.0, None), (10.0, 4.0, 10.0, 120.0))
    steps = build_steps(r, load_station(station_path))
    blocks, current = [], None
    for s in steps:
        if isinstance(s, SetFlow) and s.a:
            current = [s.label]
            blocks.append(current)
        elif isinstance(s, ConstantCurrent) and current is not None and s.duration_s:
            current += [round(abs(s.current_A), 4), s.duration_s]
    assert [b[0] for b in blocks] == ["Column 1: flow 15/6 mL/min, 5 mA/cm²", "Column 2: flow 10/4 mL/min, 5 mA/cm²",
                                      "Column 3: flow 10/4 mL/min, 10 mA/cm², half-cycle 2 min"]
    default = r.sequence.half_cycle_s
    assert [b[2] for b in blocks] == [default, default, 120.0]       # blank (0) = Sequence tab default
    area = r.area_cm2
    assert [b[1] for b in blocks] == [round(5e-3 * area, 4), round(5e-3 * area, 4), round(10e-3 * area, 4)]
    p.write_text(text.replace("current_density_mA_cm2 = 15.625", "current_density_mA_cm2 = [5, 5, 10]"))
    with pytest.raises(ConfigError, match="one current density per step"):
        load_recipe(p)
