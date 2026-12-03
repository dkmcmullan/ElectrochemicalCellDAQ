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
    setup.child("Experiment").child("setup/flows_ml_min").setValue("ten")
    with pytest.raises(ValueError, match="Flows"):
        read_tree(SETUP_FORM, setup, recipe)


def test_window_runs_and_aborts_a_fake_run(app, root, tmp_path):
    from daq3.apps.control.window import ControlWindow
    w = ControlWindow(root / "station.toml", root / "recipes" / "quick_check.toml", tmp_path / "runs", fake=True)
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
