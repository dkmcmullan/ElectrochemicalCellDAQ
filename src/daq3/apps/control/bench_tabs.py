"""Admin tab (station.toml) and Manual tab (manual sessions + pump calibration)."""
from __future__ import annotations

import hashlib
import math
from datetime import datetime
from pathlib import Path

from pyqtgraph.parametertree import ParameterTree
from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtWidgets import (QAbstractItemView, QDoubleSpinBox, QFormLayout, QGroupBox,
                               QHBoxLayout, QHeaderView, QLabel, QLineEdit, QPushButton, QScrollArea,
                               QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from daq3.apps.control.forms import STATION_FORM, build_tree, read_tree

V2_THERMISTOR_SHA = "4dd6b3c2a9c13d1aa7dfb470b058da74cfe28f787a6024e3ad374b9bef51ffd0"
BANNER = ("background:#fff4d6; border:1px solid #fbb315; border-radius:4px; padding:8px")


class AdminTab(QWidget):
    """Edits station.toml. Validated before saving; comments in the file are kept."""
    save_requested = Signal()
    revert_requested = Signal()

    def __init__(self):
        super().__init__()
        banner = QLabel("⚠ <b>Bench settings.</b> These describe the hardware (addresses, wiring, safety limits, "
                        "calibrations). Change them only when the hardware changes. Saved to <b>station.toml</b>; "
                        "every run keeps a frozen copy of what it used.")
        banner.setWordWrap(True)
        banner.setStyleSheet(BANNER)
        self.tree_widget = ParameterTree(showHeader=False)
        self.tree = None
        self.calibration = QLabel()
        self.calibration.setTextFormat(Qt.RichText)
        self.calibration.setWordWrap(True)
        cal_box = QGroupBox("Calibration status")
        QVBoxLayout(cal_box).addWidget(self.calibration)
        self.message = QLabel()
        self.message.setWordWrap(True)
        self.save = QPushButton("Save station.toml")
        self.save.clicked.connect(self.save_requested)
        self.revert = QPushButton("Revert")
        self.revert.clicked.connect(self.revert_requested)
        buttons = QHBoxLayout()
        buttons.addWidget(self.message, 1)
        buttons.addWidget(self.revert)
        buttons.addWidget(self.save)
        lay = QVBoxLayout(self)
        lay.addWidget(banner)
        lay.addWidget(self.tree_widget, 1)
        lay.addWidget(cal_box)
        lay.addLayout(buttons)

    def load(self, station: dict, on_edit):
        self.tree = build_tree(STATION_FORM, station)
        self.tree.sigTreeStateChanged.connect(lambda *_: on_edit())
        self.tree_widget.setParameters(self.tree, showTop=False)

    def values(self, station: dict) -> dict:
        return read_tree(STATION_FORM, self.tree, station)

    def set_locked(self, locked: bool):
        self.tree_widget.setEnabled(not locked)
        self.save.setEnabled(not locked)
        self.revert.setEnabled(not locked)

    def show_calibration(self, cfg, curves: dict | None, error: str | None = None):
        if error:
            self.calibration.setText(f"<span style='color:#dc3c3d'>✖ {error}</span>")
            return
        t = cfg.thermistor_calibration
        sha = hashlib.sha256(t.read_bytes()).hexdigest()
        same = "✔ identical to the v2 file" if sha == V2_THERMISTOR_SHA else "differs from the v2 file"
        lines = [f"<b>Thermistors:</b> {t.name} · SHA-256 {sha[:12]}… · {same} · "
                 f"modified {datetime.fromtimestamp(t.stat().st_mtime):%Y-%m-%d}"]
        p = cfg.pump_calibration
        for pump, c in (curves or {}).items():
            mark = {"provisional": "⚠", "exact": "✔", "measured": "✔"}.get(c.status, "")
            lo, hi = c.flow_range
            lines.append(f"<b>Pump {pump}:</b> {p.name} · {mark} {c.status} · covers {lo:g}–{hi:g} mL/min")
        lines.append(f"<span style='color:#666'>Pump file modified {datetime.fromtimestamp(p.stat().st_mtime):%Y-%m-%d}. "
                     "Recalibrate from the Manual tab.</span>")
        self.calibration.setText("<br>".join(lines))


class _NumberBox(QDoubleSpinBox):
    """A spin box you can type into. A plain QDoubleSpinBox with a unit suffix rejects most typing:
    a click lands the cursor in the suffix, where Backspace does nothing, and once every decimal
    place is filled any new digit is refused. Selecting the whole number on focus makes typing
    replace it, which is what people expect."""

    def __init__(self):
        super().__init__()
        self._fresh = True                          # next click selects everything
        self.lineEdit().installEventFilter(self)   # clicks land on the inner line edit

    def eventFilter(self, obj, e):
        if e.type() == QEvent.MouseButtonRelease and self._fresh:
            self._fresh = False
            self.selectAll()
        return super().eventFilter(obj, e)

    def focusInEvent(self, e):
        super().focusInEvent(e)
        QTimer.singleShot(0, self.selectAll)        # Tab in: typing replaces the number

    def focusOutEvent(self, e):
        self._fresh = True
        super().focusOutEvent(e)


def _spin(lo, hi, value, step, suffix, decimals=3):
    s = _NumberBox()
    s.setCorrectionMode(QDoubleSpinBox.CorrectToNearestValue)    # out-of-range typing snaps to the limit
    s.setRange(lo, hi)
    s.setDecimals(decimals)
    s.setSingleStep(step)
    s.setValue(value)
    s.setSuffix(suffix)
    return s


class ManualTab(QWidget):
    """Manual control. Every action goes through the engine as a logged, safety-checked step
    inside a manual session, which has its own run folder (MANUAL_...)."""
    start_session = Signal(float)          # initial net charge [C]
    end_session = Signal()
    action = Signal(str, dict)             # ManualAction(kind, params)
    use_last_charge = Signal()
    save_calibration = Signal(list)        # [(pump, mA, display flow)]

    def __init__(self):
        super().__init__()
        inner = QWidget()
        left, right = QVBoxLayout(), QVBoxLayout()
        cols = QHBoxLayout(inner)
        cols.addLayout(left, 1)
        cols.addLayout(right, 1)

        # --- session
        s = QGroupBox("Session")
        sl = QFormLayout(s)
        self.initial_charge = _spin(-1e6, 1e6, 0.0, 10, " C", 2)
        self.last_charge_btn = QPushButton("Use last run's final charge")
        self.last_charge_btn.clicked.connect(self.use_last_charge)
        row = QHBoxLayout()
        row.addWidget(self.initial_charge)
        row.addWidget(self.last_charge_btn)
        sl.addRow("Net charge at start", row)
        self.start_btn = QPushButton("Start manual session")
        self.start_btn.clicked.connect(lambda: self.start_session.emit(self.initial_charge.value()))
        self.end_btn = QPushButton("End session")
        self.end_btn.clicked.connect(self.end_session)
        row = QHBoxLayout()
        row.addWidget(self.start_btn)
        row.addWidget(self.end_btn)
        sl.addRow(row)
        hint = QLabel("A session scans and logs continuously, like a run. Each action below runs with the same "
                      "safety checks. ABORT ends the session (current off, then pumps off). Charge and SOC use the "
                      "electrolytes on the Test setup tab, starting from the net charge above.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#666")
        sl.addRow(hint)
        self.state = QLabel("No session")
        self.state.setStyleSheet("font-weight:bold")
        sl.addRow("Now", self.state)
        left.addWidget(s)

        # --- readout
        r = QGroupBox("Latest scan")
        rl = QFormLayout(r)
        self.readout = {}
        for key, label in (("Q_C", "Net charge [C]"), ("soc_A", "SOC A"), ("soc_B", "SOC B"),
                           ("V_agilent_V", "Cell voltage, Agilent [V]"), ("I_A", "Current [A]"),
                           ("flow_A_ml_min", "Flow A [mL/min]"), ("flow_B_ml_min", "Flow B [mL/min]"),
                           ("pump_A_mA", "Pump A [mA]"), ("pump_B_mA", "Pump B [mA]")):
            lab = QLabel("–")
            lab.setAlignment(Qt.AlignRight)
            rl.addRow(label, lab)
            self.readout[key] = lab
        right.addWidget(r)

        # --- pumps
        p = QGroupBox("Pumps (calibrated flow)")
        pl = QFormLayout(p)
        self.flow_a = _spin(0, 105, 8, 0.5, " mL/min", 2)
        self.flow_b = _spin(0, 105, 8, 0.5, " mL/min", 2)
        pl.addRow("Pump A (iron)", self.flow_a)
        pl.addRow("Pump B (iodine)", self.flow_b)
        b1, b2 = QPushButton("Set flows"), QPushButton("Pumps off")
        b1.clicked.connect(lambda: self.action.emit("set_flow", {"A_ml_min": self.flow_a.value(),
                                                                 "B_ml_min": self.flow_b.value()}))
        b2.clicked.connect(lambda: self.action.emit("set_flow", {"A_ml_min": 0, "B_ml_min": 0}))
        row = QHBoxLayout()
        row.addWidget(b1)
        row.addWidget(b2)
        pl.addRow(row)
        left.addWidget(p)

        # --- current
        c = QGroupBox("Current")
        cl = QFormLayout(c)
        self.current = _spin(-10, 10, -0.1, 0.05, " A", 4)
        self.duration = _spin(1, 86400, 60, 10, " s", 0)
        cl.addRow("Current (sign as the potentiostat sees it)", self.current)
        cl.addRow("Duration", self.duration)
        b3 = QPushButton("Apply current")
        b3.clicked.connect(lambda: self.action.emit("apply_current", {"current_A": self.current.value(),
                                                                      "duration_s": self.duration.value()}))
        cl.addRow(b3)
        self.return_mag = _spin(0.001, 10, 1.0, 0.1, " A", 3)
        self.return_tol = _spin(0.01, 100, 1.0, 0.1, " C", 2)
        cl.addRow("Return at", self.return_mag)
        cl.addRow("Within", self.return_tol)
        b4 = QPushButton("Return net charge to 0")
        b4.clicked.connect(lambda: self.action.emit("return_charge", {"current_A": self.return_mag.value(),
                                                                      "tolerance_C": self.return_tol.value()}))
        cl.addRow(b4)
        right.addWidget(c)

        # --- EIS
        e = QGroupBox("EIS")
        el = QVBoxLayout(e)
        self.eis_info = QLabel("Uses the EIS settings on the Sequence tab.")
        self.eis_info.setWordWrap(True)
        b5 = QPushButton("Run EIS at OCV")
        b5.clicked.connect(lambda: self.action.emit("eis", {}))
        el.addWidget(self.eis_info)
        el.addWidget(b5)
        left.addWidget(e)

        # --- pump calibration
        k = QGroupBox("Pump calibration (pump display vs commanded current)")
        kl = QVBoxLayout(k)
        steps = QLabel("1. Set the points and Build. 2. Select a row and <b>Set this point</b> (both pumps get the "
                       "same current). 3. When the displays settle, type both readings into the row. "
                       "4. Repeat for every row (up, then down). 5. <b>Save calibration</b>.")
        steps.setWordWrap(True)
        kl.addWidget(steps)
        row = QHBoxLayout()
        self.points = QLineEdit("4.8, 5.0, 5.2, 5.5, 5.8, 6.1, 6.4, 6.8")
        row.addWidget(QLabel("Currents [mA]:"))
        row.addWidget(self.points, 1)
        build = QPushButton("Build point list")
        build.clicked.connect(self._build_points)
        row.addWidget(build)
        kl.addLayout(row)
        self.cal = QTableWidget(0, 4)
        self.cal.setHorizontalHeaderLabels(("Sweep", "mA", "Pump A display [mL/min]", "Pump B display [mL/min]"))
        self.cal.verticalHeader().setVisible(False)
        self.cal.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.cal.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.cal.setMinimumHeight(220)
        kl.addWidget(self.cal)
        row = QHBoxLayout()
        set_pt = QPushButton("Set this point")
        set_pt.clicked.connect(self._set_point)
        save = QPushButton("Save calibration…")
        save.clicked.connect(self._save_cal)
        row.addWidget(set_pt)
        row.addStretch(1)
        row.addWidget(save)
        kl.addLayout(row)
        right.addWidget(k)
        left.addStretch(1)

        self.action_buttons = [b1, b2, b3, b4, b5, set_pt]
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(inner)
        QVBoxLayout(self).addWidget(scroll)
        self.set_mode(session=False, idle=False, can_start=True)

    def set_mode(self, session: bool, idle: bool, can_start: bool):
        self.start_btn.setEnabled(can_start and not session)
        self.initial_charge.setEnabled(can_start and not session)
        self.last_charge_btn.setEnabled(can_start and not session)
        self.end_btn.setEnabled(session)
        for b in self.action_buttons:
            b.setEnabled(session and idle)

    def show_sample(self, row: dict, status: dict):
        for key, lab in self.readout.items():
            v = row.get(key)
            lab.setText("–" if v is None or not math.isfinite(v) else f"{v:.4g}")
        self.state.setText(f"{status.get('step_label') or ''} · {status.get('waiting_for') or ''}")

    def _build_points(self):
        try:
            pts = [float(x) for x in self.points.text().replace(";", ",").split(",") if x.strip()]
        except ValueError:
            return
        rows = [("up", m) for m in sorted(pts)] + [("down", m) for m in sorted(pts, reverse=True)]
        self.cal.setRowCount(len(rows))
        for r, (sweep, mA) in enumerate(rows):
            for c, text in enumerate((sweep, f"{mA:g}", "", "")):
                item = QTableWidgetItem(text)
                if c < 2:
                    item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                self.cal.setItem(r, c, item)
        self.cal.selectRow(0)

    def _set_point(self):
        r = self.cal.currentRow()
        if r < 0:
            return
        mA = float(self.cal.item(r, 1).text())
        self.action.emit("set_pump_mA", {"A_mA": mA, "B_mA": mA})

    def _save_cal(self):
        readings = []
        for r in range(self.cal.rowCount()):
            mA = float(self.cal.item(r, 1).text())
            for col, pump in ((2, "A"), (3, "B")):
                text = (self.cal.item(r, col).text() if self.cal.item(r, col) else "").strip()
                if text:
                    try:
                        readings.append((pump, mA, float(text)))
                    except ValueError:
                        pass
        self.save_calibration.emit(readings)
