"""The control window: status bar + tabs, wired to the engine thread and the run database.

    python -m daq3 gui --fake                       # simulated instruments
    python -m daq3 gui --fake --recipe recipes/flow_sweep_draft8.toml

Tabs: Test setup, Sequence (the recipe), Live monitor, EIS history, Event log, Manual (manual sessions,
pump calibration), Admin (station.toml).

Commands go to the engine's queue (Start, Abort, Note). Everything shown comes
from reading run.db, exactly like the web viewer will.
"""
from __future__ import annotations

import subprocess
import sys
import tomllib
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QApplication, QDoubleSpinBox, QFileDialog, QFrame, QHBoxLayout, QLabel,
                               QMainWindow, QMessageBox, QPushButton, QTabWidget, QVBoxLayout, QWidget)

from daq3.apps.control.bench_tabs import AdminTab, ManualTab
from daq3.apps.control.feed import RunFeed, last_final_charge
from daq3.apps.control.forms import SEQUENCE_FORM, SETUP_FORM, read_tree, sweep_to_recipe, to_toml
from daq3.apps.control.tabs import EisHistoryTab, LogTab, MonitorTab, SequenceTab, SetupTab, hms
from daq3.core.config import parse_station, update_toml
from daq3.core.pumps import load_pump_calibration, write_pump_calibration
from daq3.core.thermistor import load_thermistor_calibration
from daq3.engine.engine import (Abort, EndManual, Engine, ManualAction, Note, Quit, StartManual, StartRun,
                                load_everything)

STATE_STYLE = {
    "IDLE": ("#666666", "IDLE"), "RUNNING": ("#257de0", "RUNNING"), "COMPLETE": ("#0aac23", "COMPLETE"),
    "ABORTED_BY_USER": ("#f18a59", "ABORTED"), "FAULT": ("#dc3c3d", "FAULT"), "ERROR": ("#dc3c3d", "ERROR"),
    "SHUTDOWN_ERROR": ("#dc3c3d", "SHUTDOWN ERROR – CHECK HARDWARE"), "VIEWING": ("#666666", "VIEWING"),
    "STALE": ("#dc3c3d", "NO DATA – CHECK DAQ"), "MANUAL": ("#6a4ce2", "MANUAL"),
}


class StatusBar(QFrame):
    """Always visible above the tabs: state, step, what it's waiting for, time, warnings, Start/ABORT."""

    def __init__(self, fake: bool):
        super().__init__()
        self.setFrameShape(QFrame.StyledPanel)
        self.state = QLabel()
        self.state.setAlignment(Qt.AlignCenter)
        self.state.setMinimumWidth(130)
        self.step = QLabel("No run")
        self.step.setStyleSheet("font-weight: bold")
        self.waiting = QLabel("")
        self.waiting.setWordWrap(True)
        self.times = QLabel("")
        self.warnings = QLabel("")
        self.start = QPushButton("Start run")
        self.start.setMinimumHeight(40)
        self.abort = QPushButton("ABORT")
        self.abort.setMinimumHeight(40)
        self.abort.setMinimumWidth(110)
        self.abort.setStyleSheet("QPushButton {background:#dc3c3d; color:white; font-weight:bold; font-size:14px}"
                                 "QPushButton:disabled {background:#e8b4b4}")
        self.speed = QDoubleSpinBox()
        self.speed.setRange(0, 5000)
        self.speed.setDecimals(0)
        self.speed.setValue(50)
        self.speed.setPrefix("sim ×")
        self.speed.setToolTip("Simulated seconds per real second (0 = as fast as possible)")
        self.speed.setVisible(fake)
        text = QVBoxLayout()
        text.addWidget(self.step)
        text.addWidget(self.waiting)
        row = QHBoxLayout()
        row.addWidget(self.times)
        row.addWidget(self.warnings)
        row.addStretch(1)
        text.addLayout(row)
        lay = QHBoxLayout(self)
        lay.addWidget(self.state)
        lay.addLayout(text, 1)
        lay.addWidget(self.speed)
        lay.addWidget(self.start)
        lay.addWidget(self.abort)
        self.set_state("IDLE")

    def set_state(self, key: str):
        color, text = STATE_STYLE.get(key, ("#666666", key))
        self.state.setText(text)
        self.state.setStyleSheet(f"background:{color}; color:white; font-weight:bold; padding:8px; border-radius:4px")


class ControlWindow(QMainWindow):
    def __init__(self, station: Path, recipe: Path, runs_dir: Path, fake: bool):
        super().__init__()
        self.station, self.recipe_path, self.runs_dir, self.fake = Path(station), Path(recipe), Path(runs_dir), fake
        self.engine = Engine()
        self.engine.start()
        self.feed: RunFeed | None = None
        self.mode = "editing"           # editing | running | manual | viewing
        self.plan = None
        self.recipe_dict: dict = {}
        self.dirty = False

        self.status = StatusBar(fake)
        self.status.start.clicked.connect(self.start_run)
        self.status.abort.clicked.connect(self.abort_run)
        self.setup_tab, self.sequence_tab = SetupTab(), SequenceTab()
        self.monitor_tab, self.log_tab = MonitorTab(), LogTab()
        self.eis_tab = EisHistoryTab()
        self.manual_tab, self.admin_tab = ManualTab(), AdminTab()
        self.log_tab.note_added.connect(lambda text: self.engine.commands.put(Note(text)))
        self.manual_tab.start_session.connect(self.start_manual)
        self.manual_tab.end_session.connect(lambda: self.engine.commands.put(EndManual()))
        self.manual_tab.action.connect(lambda kind, params: self.engine.commands.put(ManualAction(kind, params)))
        self.manual_tab.use_last_charge.connect(self._use_last_charge)
        self.manual_tab.save_calibration.connect(self._save_pump_calibration)
        self.admin_tab.save_requested.connect(self.save_station)
        self.admin_tab.revert_requested.connect(self.load_station)
        self.tabs = QTabWidget()
        for w, name in ((self.setup_tab, "Test setup"), (self.sequence_tab, "Sequence"),
                        (self.monitor_tab, "Live monitor"), (self.eis_tab, "EIS history"),
                        (self.log_tab, "Event log"),
                        (self.manual_tab, "Manual"), (self.admin_tab, "Admin")):
            self.tabs.addTab(w, name)

        self.recipe_label = QLabel()
        bar = QHBoxLayout()
        for text, slot in (("Open recipe…", self.open_recipe), ("Save recipe", self.save_recipe),
                           ("Save recipe as…", self.save_recipe_as)):
            b = QPushButton(text)
            b.clicked.connect(slot)
            bar.addWidget(b)
            setattr(self, f"btn_{slot.__name__}", b)
        bar.addWidget(self.recipe_label, 1)
        self.btn_open_run = QPushButton("Open run…")
        self.btn_open_run.clicked.connect(self.open_run)
        self.btn_back = QPushButton("Back to editing")
        self.btn_back.clicked.connect(self.back_to_editing)
        bar.addWidget(self.btn_open_run)
        bar.addWidget(self.btn_back)

        central = QWidget()
        lay = QVBoxLayout(central)
        lay.addLayout(bar)
        lay.addWidget(self.status)
        lay.addWidget(self.tabs, 1)
        self.setCentralWidget(central)
        self.resize(1400, 900)

        self.replan_timer = QTimer(self, singleShot=True, interval=300, timeout=self.replan)
        self.setup_tab.edited.connect(self._edited)
        self.sequence_tab.edited.connect(self._edited)
        self.poll_timer = QTimer(self, interval=1000, timeout=self.poll)
        self.poll_timer.start()
        self.station_dirty = False
        self.load_station()
        self.load_recipe(self.recipe_path)

    # ------------------------------------------------------------------ recipe editing
    def load_recipe(self, path: Path):
        self.recipe_path = Path(path)
        self.recipe_text = self.recipe_path.read_text(encoding="utf-8")
        self.recipe_dict = tomllib.loads(self.recipe_text)
        self.setup_tab.load(self.recipe_dict)
        self.sequence_tab.load(self.recipe_dict)
        self.dirty = False
        self.replan()

    def current_recipe(self) -> dict:
        d = read_tree(SETUP_FORM, self.setup_tab.tree, self.recipe_dict)
        d = sweep_to_recipe(self.setup_tab.sweep.cells(), d)
        return read_tree(SEQUENCE_FORM, self.sequence_tab.form.tree, d)

    def _edited(self):
        self.dirty = True
        self.replan_timer.start()

    def replan(self):
        self._update_title()
        if self.mode != "editing":
            return
        try:
            text = to_toml(self.current_recipe(), self.recipe_text)
            *_, self.plan = load_everything(self.station, recipe_text=text)
            self.sequence_tab.show_plan(self.plan)
        except Exception as e:  # noqa: BLE001 - show any config problem to the user
            self.plan = None
            self.sequence_tab.show_plan(None, error=str(e))
        self._update_controls()

    def open_recipe(self):
        if self.dirty and not self._confirm("Discard unsaved recipe changes?"):
            return
        path, _ = QFileDialog.getOpenFileName(self, "Open recipe", str(self.recipe_path.parent), "Recipes (*.toml)")
        if path:
            self.back_to_editing()
            self.load_recipe(Path(path))

    def save_recipe(self):
        try:
            text = to_toml(self.current_recipe(), self.recipe_text)
        except ValueError as e:
            QMessageBox.warning(self, "Can't save", str(e))
            return
        self.recipe_path.write_text(text, encoding="utf-8")
        self.recipe_text, self.recipe_dict = text, tomllib.loads(text)
        self.dirty = False
        self._update_title()

    def save_recipe_as(self):
        path, _ = QFileDialog.getSaveFileName(self, "Save recipe as", str(self.recipe_path), "Recipes (*.toml)")
        if path:
            self.recipe_path = Path(path)
            self.save_recipe()

    # ------------------------------------------------------------------ station (Admin tab)
    def load_station(self):
        self.station_text = self.station.read_text(encoding="utf-8")
        self.station_dict = tomllib.loads(self.station_text)
        self.admin_tab.load(self.station_dict, self._station_edited)
        self.station_dirty = False
        self.admin_tab.message.setText("")
        self._show_calibration(self.station_text)
        if self.recipe_dict:
            self.replan()

    def _station_edited(self):
        self.station_dirty = True
        self.admin_tab.message.setText("<b>Unsaved station changes.</b> Save or Revert before starting anything.")
        self._update_controls()

    def _show_calibration(self, text):
        try:
            cfg = parse_station(text, self.station.name, self.station.parent)
            load_thermistor_calibration(cfg.thermistor_calibration, cfg.agilent.slot, cfg.agilent.thermistors)
            curves, _ = load_pump_calibration(cfg.pump_calibration)
            self.admin_tab.show_calibration(cfg, curves)
            return None
        except Exception as e:  # noqa: BLE001
            self.admin_tab.show_calibration(None, None, error=str(e))
            return str(e)

    def save_station(self):
        try:
            text = update_toml(self.station_text, self.admin_tab.values(self.station_dict))
        except ValueError as e:
            self.admin_tab.message.setText(f"<span style='color:#dc3c3d'>✖ {e}</span>")
            return
        problem = self._show_calibration(text)
        if problem:
            self.admin_tab.message.setText(f"<span style='color:#dc3c3d'>✖ Not saved: {problem}</span>")
            return
        self.station.write_text(text, encoding="utf-8")
        self.load_station()
        self.admin_tab.message.setText("✔ Saved station.toml")
        self._update_controls()

    # ------------------------------------------------------------------ manual sessions
    def start_manual(self, initial_charge: float):
        if self.engine.state != "IDLE" or self.station_dirty:
            return
        try:
            text = to_toml(self.current_recipe(), self.recipe_text)
        except ValueError as e:
            QMessageBox.warning(self, "Can't start", str(e))
            return
        self._attach(None)
        self.mode = "manual"
        speed = self.status.speed.value() if self.fake else 0.0
        self.engine.commands.put(StartManual(self.station, self.runs_dir, text, fake=self.fake, speed=speed,
                                             initial_charge_C=initial_charge))
        self._update_controls()

    def _use_last_charge(self):
        found = last_final_charge(self.runs_dir)
        if found is None:
            QMessageBox.information(self, "No runs", f"No finished runs in {self.runs_dir}.")
            return
        name, q = found
        self.manual_tab.initial_charge.setValue(q)
        self.manual_tab.initial_charge.setToolTip(f"From {name}")

    def _save_pump_calibration(self, readings):
        default = self.station.parent / "calibration" / f"pump_calibration_mA_{datetime.now():%Y%m%d}.csv"
        path, _ = QFileDialog.getSaveFileName(self, "Save pump calibration", str(default), "CSV (*.csv)")
        if not path:
            return
        source = self.feed.folder.name if self.feed else "manual"
        try:
            write_pump_calibration(Path(path), readings, source)
        except ValueError as e:
            QMessageBox.warning(self, "Calibration not saved", str(e))
            return
        if self._confirm(f"Saved {Path(path).name}.\n\nUse it as the station's pump calibration? "
                         "(Admin tab, applies to the next run or session.)", default_yes=True):
            try:
                rel = Path(path).resolve().relative_to(self.station.parent.resolve()).as_posix()
            except ValueError:
                rel = str(Path(path).resolve())
            self.station_dict.setdefault("calibration", {})["pumps"] = rel
            self.admin_tab.load(self.station_dict, self._station_edited)
            self._station_edited()
            self.tabs.setCurrentWidget(self.admin_tab)

    # ------------------------------------------------------------------ runs
    def start_run(self):
        if not (self.plan and self.plan.ok and self.engine.state == "IDLE") or self.station_dirty:
            return
        text = to_toml(self.current_recipe(), self.recipe_text)
        speed = self.status.speed.value() if self.fake else 0.0
        self._attach(None)
        self.mode = "running"
        self.engine.commands.put(StartRun(self.station, None, self.runs_dir, fake=self.fake, speed=speed,
                                          recipe_text=text))
        self.tabs.setCurrentWidget(self.monitor_tab)
        self._update_controls()

    def abort_run(self):
        if self.mode not in ("running", "manual"):
            return
        what = "run" if self.mode == "running" else "manual session"
        if self._confirm(f"Abort the {what}?\n\nCurrent off, then pumps off. This can't be resumed.", default_yes=True):
            self.engine.commands.put(Abort())

    def open_run(self):
        folder = QFileDialog.getExistingDirectory(self, "Open run folder", str(self.runs_dir))
        if folder and (Path(folder) / "run.db").exists():
            self.view_run(Path(folder))

    def view_run(self, folder: Path):
        self.mode = "viewing"
        self._attach(RunFeed(folder))
        self.poll()
        self._update_controls()

    def back_to_editing(self):
        if self.mode in ("running", "manual"):
            return
        self.mode = "editing"
        self._attach(None)
        self.replan()

    def _attach(self, feed: RunFeed | None):
        if self.feed:
            self.feed.close()
        self.feed = feed
        self.monitor_tab.clear()
        self.eis_tab.clear()
        self.log_tab.clear()

    # ------------------------------------------------------------------ polling
    def poll(self):
        if self.mode in ("running", "manual"):
            if self.feed is None and self.engine.run_folder:
                self._attach(RunFeed(self.engine.run_folder))
            if self.engine.finished.is_set() and self.engine.state == "IDLE":
                self._run_finished()
        if self.feed:
            new_s, new_e, steps_changed = self.feed.poll()
            self.monitor_tab.add_samples(new_s)
            self.log_tab.add_events(new_e)
            st = self.feed.status
            if self.mode == "manual":
                if new_s:
                    self.manual_tab.show_sample(new_s[-1], st)
                self.manual_tab.set_mode(session=True, idle=st.get("step_label") == "Manual: idle",
                                         can_start=False)
            if steps_changed or new_s:
                self.sequence_tab.show_run(self.feed.steps, st)
                t_now = self.feed.samples[-1]["t_run_s"] if self.feed.samples else 0
                self.monitor_tab.set_current_regions(self.feed.steps, t_now)
            if len(self.feed.spectra) != len(self.eis_tab.cards):      # a new sweep (or a new feed)
                sweeps = self.feed.eis_rows()
                self.monitor_tab.show_eis(sweeps[-1] if sweeps else None)
                self.eis_tab.show_sweeps(sweeps)
        self._update_status()

    def _run_finished(self):
        was_manual = self.mode == "manual"
        self.mode = "viewing"
        if self.engine.last_error:
            QMessageBox.critical(self, "Run not started", self.engine.last_error)
            self.back_to_editing()
            return
        if was_manual:
            self.manual_tab.state.setText(f"Session ended: {self.engine.last_outcome}")
        elif self.feed:
            self.feed.poll()
            folder = self.feed.folder
            # Separate process: a plotting problem can never touch the run or its data.
            subprocess.Popen([sys.executable, "-m", "daq3", "report", str(folder)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self._update_controls()

    def _update_status(self):
        sb = self.status
        if self.feed is None:
            sb.set_state("IDLE" if self.mode == "editing" else "MANUAL" if self.mode == "manual" else "RUNNING")
            sb.step.setText("No run" if self.mode == "editing" else "Starting…")
            sb.waiting.setText("Edit the recipe, check the Sequence tab, then Start." if self.mode == "editing" else "")
            sb.times.setText("")
            sb.warnings.setText("")
            return
        st, meta = self.feed.status, self.feed.meta
        state = st.get("engine_state") or "STARTING"
        live = {"running": "RUNNING", "manual": "MANUAL"}.get(self.mode, "VIEWING")
        key = st.get("outcome") if state == "DONE" else live
        age = self.feed.heartbeat_age_s()
        if self.mode in ("running", "manual") and meta.get("mode", "").startswith("LIVE") and age is not None and age > 30:
            key = "STALE"
        sb.set_state(key or "RUNNING")
        n = len(self.feed.steps)
        idx = st.get("step_idx")
        where = (f"step {idx}/{n - 1}: {st.get('step_label') or ''}" if idx is not None and self.mode != "manual"
                 else st.get("step_label") or "")
        sb.step.setText(f"{meta.get('name', self.feed.folder.name)}" + (f"  ·  {where}" if where else ""))
        sb.waiting.setText(st.get("waiting_for") or "")
        remaining = self._remaining(st)
        sb.times.setText(f"Elapsed {hms(st.get('t_run_s'))}" + (f"   ·   remaining ~{remaining}" if remaining else ""))
        w = st.get("warning_count") or 0
        last = st.get("last_warning")
        sb.warnings.setText(f"   ·   {w} warning{'s' if w != 1 else ''}" + (f" (latest: {last})" if last else ""))

    def _remaining(self, st) -> str:
        if self.mode != "running" or not self.feed.steps:
            return ""
        idx = st.get("step_idx") or 0
        t = st.get("t_run_s") or 0
        lo = hi = 0.0
        for s in self.feed.steps:
            if s["idx"] < idx or s.get("ended_run_s") is not None:
                continue
            spent = t - s["started_run_s"] if s["idx"] == idx and s.get("started_run_s") is not None else 0
            lo += max(0.0, (s["est_min_s"] or 0) - spent)
            hi += max(0.0, (s["est_max_s"] or 0) - spent)
        f = lambda x: f"{int(x // 3600)}:{int(x % 3600 // 60):02d}"  # noqa: E731
        return f"{f(lo)}" if abs(hi - lo) < 60 else f"{f(lo)}–{f(hi)} h"

    # ------------------------------------------------------------------ helpers
    def _update_controls(self):
        busy = self.mode in ("running", "manual")
        editing = self.mode == "editing"
        self.setup_tab.set_locked(not editing)
        self.sequence_tab.set_locked(not editing)
        self.admin_tab.set_locked(busy)
        self.status.start.setEnabled(editing and self.plan is not None and self.plan.ok
                                     and self.engine.state == "IDLE" and not self.station_dirty)
        self.status.start.setToolTip("" if self.status.start.isEnabled() else
                                     "Save or revert the Admin tab first" if self.station_dirty else
                                     "Fix the problems on the Sequence tab first" if editing else "")
        self.status.abort.setEnabled(busy)
        self.status.speed.setEnabled(not busy)
        self.log_tab.set_notes_enabled(busy)
        if self.mode != "manual":
            self.manual_tab.set_mode(session=False, idle=False,
                                     can_start=not busy and self.engine.state == "IDLE" and not self.station_dirty)
        for b in (self.btn_open_recipe, self.btn_save_recipe, self.btn_save_recipe_as, self.btn_open_run):
            b.setEnabled(not busy)
        self.btn_back.setVisible(self.mode == "viewing")
        self._update_title()

    def _update_title(self):
        sim = "  [SIMULATION]" if self.fake else ""
        star = "*" if self.dirty else ""
        self.recipe_label.setText(f"  Recipe: <b>{self.recipe_path.name}{star}</b>   Station: {self.station.name}")
        self.setWindowTitle(f"DAQ v3 – {self.recipe_path.name}{star}{sim}")

    def _confirm(self, text: str, default_yes: bool = False) -> bool:
        box = QMessageBox(QMessageBox.Warning, "DAQ v3", text, QMessageBox.Yes | QMessageBox.No, self)
        box.setDefaultButton(QMessageBox.Yes if default_yes else QMessageBox.No)
        return box.exec() == QMessageBox.Yes

    def closeEvent(self, event):
        if self.mode in ("running", "manual"):
            if not self._confirm("A run or manual session is going. Abort it and close?"):
                event.ignore()
                return
            self.engine.commands.put(Abort())
            self.engine.finished.wait(timeout=30)
        self.engine.commands.put(Quit())
        event.accept()


def main(station: str, recipe: str, runs_dir: str, fake: bool) -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    w = ControlWindow(Path(station), Path(recipe), Path(runs_dir), fake)
    w.show()
    return app.exec()
