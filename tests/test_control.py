"""Stage 3a: control window. Runs headless (Qt offscreen); skipped if PySide6 isn't installed."""
import os
import time
import tomllib

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pyqtgraph")

from PySide6.QtWidgets import QApplication  # noqa: E402

from daq3.apps.control.forms import SEQUENCE_FORM, SETUP_FORM, build_tree, read_tree  # noqa: E402
from daq3.engine.engine import Abort  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def pump(app, seconds):
    t = time.time()
    while time.time() - t < seconds:
        app.processEvents()
        time.sleep(0.02)


def test_forms_round_trip_the_recipe(app, quick_recipe):
    recipe = tomllib.loads(quick_recipe.read_text())
    out = read_tree(SETUP_FORM, build_tree(SETUP_FORM, recipe), recipe)
    out = read_tree(SEQUENCE_FORM, build_tree(SEQUENCE_FORM, recipe), out)
    assert out == recipe


def test_forms_edit_minutes_and_flows(app, quick_recipe):
    recipe = tomllib.loads(quick_recipe.read_text())
    seq = build_tree(SEQUENCE_FORM, recipe)
    seq.child("Half-cycle").child("sequence/half_cycle_s").setValue(15)        # minutes
    setup = build_tree(SETUP_FORM, recipe)
    setup.child("Experiment").child("setup/flows_ml_min").setValue("10, 7.5")
    out = read_tree(SETUP_FORM, setup, read_tree(SEQUENCE_FORM, seq, recipe))
    assert out["sequence"]["half_cycle_s"] == 900
    assert out["setup"]["flows_ml_min"] == [10, 7.5]
    assert out["setup"]["flows_B_ml_min"] == []                                 # blank = same as A
    setup.child("Experiment").child("setup/flows_B_ml_min").setValue("4, 3")
    assert read_tree(SETUP_FORM, setup, recipe)["setup"]["flows_B_ml_min"] == [4, 3]
    setup.child("Experiment").child("setup/flows_B_ml_min").setValue("")
    setup.child("Experiment").child("setup/flows_ml_min").setValue("ten")
    with pytest.raises(ValueError, match="Flows"):
        read_tree(SETUP_FORM, setup, recipe)


def test_window_runs_and_aborts_a_fake_run(app, root, tmp_path, bench):
    from daq3.apps.control.window import ControlWindow
    w = ControlWindow(bench / "station.toml", bench / "recipes" / "quick_check.toml", tmp_path / "runs", fake=True)
    try:
        pump(app, 0.5)
        assert w.plan.ok and w.status.start.isEnabled()
        # an edit that breaks the plan blocks Start
        w.sequence_tab.form.tree.child("Half-cycle").child("sequence/half_cycle_s").setValue(200)  # 200 min
        pump(app, 0.6)
        assert not w.plan.ok and not w.status.start.isEnabled()
        w.sequence_tab.form.tree.child("Half-cycle").child("sequence/half_cycle_s").setValue(10)
        pump(app, 0.6)
        assert w.plan.ok
        w.status.speed.setValue(200)
        w.start_run()
        deadline = time.time() + 20
        while (w.feed is None or not w.feed.samples) and time.time() < deadline:
            pump(app, 0.2)
        assert w.mode == "running" and w.feed.samples
        assert not w.setup_tab.tree_widget.isEnabled()           # editing locked during the run
        w.engine.commands.put(Abort())                           # what the ABORT button sends after confirming
        deadline = time.time() + 20
        while w.mode == "running" and time.time() < deadline:
            pump(app, 0.2)
        assert w.mode == "viewing" and w.engine.last_outcome == "ABORTED_BY_USER"
        assert w.status.state.text() == "ABORTED"
        w.back_to_editing()
        assert w.mode == "editing" and w.status.start.isEnabled()
    finally:
        w.close()
        pump(app, 0.2)


def test_admin_edits_block_start_until_saved_or_reverted(app, root, tmp_path, bench):
    import shutil
    from daq3.apps.control.window import ControlWindow
    # work on a copy of the station so the test can save it
    for name in ("station.toml",):
        shutil.copy(bench / name, tmp_path / name)
    shutil.copytree(bench / "calibration", tmp_path / "calibration")
    w = ControlWindow(tmp_path / "station.toml", bench / "recipes" / "quick_check.toml", tmp_path / "runs", fake=True)
    try:
        pump(app, 0.5)
        assert w.status.start.isEnabled()
        w.admin_tab.tree.child("Safety limits").child("limits/max_current_A").setValue(2.0)
        pump(app, 0.2)
        assert not w.status.start.isEnabled() and not w.manual_tab.start_btn.isEnabled()
        w.save_station()
        pump(app, 0.5)
        text = (tmp_path / "station.toml").read_text()
        assert "max_current_A = 2.0" in text
        assert "# revisit with the 10 A booster" in text            # comments survive the save
        assert w.status.start.isEnabled()
        # an invalid edit is refused and nothing is written
        w.admin_tab.tree.child("Safety limits").child("limits/soc_min").setValue(0.95)
        w.save_station()
        assert "soc_min = 0.1" in (tmp_path / "station.toml").read_text()
        assert "Not saved" in w.admin_tab.message.text() or "must be" in w.admin_tab.message.text()
    finally:
        w.close()
        pump(app, 0.2)


def test_manual_session_from_the_window(app, root, tmp_path, bench):
    from daq3.apps.control.window import ControlWindow
    w = ControlWindow(bench / "station.toml", bench / "recipes" / "quick_check.toml", tmp_path / "runs", fake=True)
    try:
        pump(app, 0.5)
        w.status.speed.setValue(500)
        w.start_manual(-50.0)
        deadline = time.time() + 20
        while not w.manual_tab.action_buttons[0].isEnabled() and time.time() < deadline:
            pump(app, 0.2)
        assert w.mode == "manual" and w.status.state.text() == "MANUAL"
        w.manual_tab.action.emit("set_flow", {"A_ml_min": 8, "B_ml_min": 8})
        pump(app, 1.0)
        w.manual_tab.action.emit("return_charge", {"current_A": 1.0, "tolerance_C": 0.5})
        pump(app, 3.0)
        w.manual_tab.end_session.emit()
        deadline = time.time() + 20
        while w.mode == "manual" and time.time() < deadline:
            pump(app, 0.2)
        assert w.engine.last_outcome == "COMPLETE"
        from daq3.apps.control.feed import last_final_charge
        name, q = last_final_charge(tmp_path / "runs")
        assert name.startswith("SIM_MANUAL_") and abs(q) < 0.5
    finally:
        w.close()
        pump(app, 0.2)


def test_latest_scan_updates_with_every_poll(app):
    """Ambient is drawn on two panels; that once made the arrays mismatch and froze Latest scan."""
    from daq3.apps.control.tabs import MonitorTab
    m = MonitorTab()
    row = lambda t, v: {"t_run_s": t, "t_unix": 1.8e9 + t, "T_ambient_C": 22.0 + t,      # noqa: E731
                        "V_agilent_V": v, "V_vsp_V": v + 0.005}
    m.add_samples([row(0.0, 0.10)])
    m.add_samples([row(5.0, 0.20), row(10.0, 0.30)])
    assert m.values["T_ambient_C"].text() == "32.000"
    assert m.values["V_agilent_V"].text() == "0.30000"
    assert m.values["dV_mV"].text() == "5.00"


def test_manual_number_boxes_accept_typing(app):
    """A click used to land the cursor in the unit suffix, where typing was refused."""
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest
    from daq3.apps.control.bench_tabs import ManualTab
    m = ManualTab()
    m.show()
    m.activateWindow()
    for name, txt, want in (("flow_a", "15", 15.0), ("flow_b", "6", 6.0), ("current", "-0.25", -0.25),
                            ("return_mag", "0.5", 0.5)):
        le = getattr(m, name).lineEdit()
        QTest.mouseClick(le, Qt.LeftButton, Qt.NoModifier, QPoint(le.width() - 3, le.height() // 2))
        pump(app, 0.05)
        QTest.keyClicks(le, txt)
        QTest.keyClick(le, Qt.Key_Tab)
        pump(app, 0.05)
        assert getattr(m, name).value() == want, name
    m.close()
