"""The tabs of the control window. Each tab only displays or edits; the window wires them up."""
from __future__ import annotations

import math
from datetime import datetime

import numpy as np
import pyqtgraph as pg
from pyqtgraph.parametertree import ParameterTree
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QFormLayout, QGroupBox, QHBoxLayout, QHeaderView,
                               QLabel, QLineEdit, QPushButton, QSplitter, QTableWidget, QTableWidgetItem,
                               QVBoxLayout, QWidget)

from daq3.apps.control.forms import SEQUENCE_FORM, SETUP_FORM, build_tree
from daq3.core.display import NEUTRAL, PANELS, SERIES_COLORS, SHADE_NEGATIVE, SHADE_POSITIVE

LEVEL_COLORS = {"WARN": "#fbb315", "FAULT": "#dc3c3d", "NOTE": "#257de0"}   # status palette; always with a label


def hms(s) -> str:
    if s is None or not math.isfinite(s):
        return "–"
    s = max(0, s)
    return f"{int(s // 3600)}:{int(s % 3600 // 60):02d}:{int(s % 60):02d}"


def hm(s) -> str:
    return "–" if s is None or not math.isfinite(s) else f"{int(s // 3600)}:{int(s % 3600 // 60):02d}"


class FormTab(QWidget):
    """A parameter tree over part of the recipe. Emits edited() on any change."""
    edited = Signal()

    def __init__(self, form, intro: str):
        super().__init__()
        self.form = form
        self.tree_widget = ParameterTree(showHeader=False)
        self.tree = None
        lay = QVBoxLayout(self)
        note = QLabel(intro)
        note.setWordWrap(True)
        lay.addWidget(note)
        lay.addWidget(self.tree_widget)

    def load(self, recipe: dict):
        self.tree = build_tree(self.form, recipe)
        self.tree.sigTreeStateChanged.connect(lambda *_: self.edited.emit())
        self.tree_widget.setParameters(self.tree, showTop=False)

    def set_locked(self, locked: bool):
        self.tree_widget.setEnabled(not locked)


class SetupTab(FormTab):
    def __init__(self):
        super().__init__(SETUP_FORM, "<b>What</b> this experiment is. Saved in the recipe file; "
                                     "locked while a run is going.")


class SequenceTab(QWidget):
    """Timing fields (top) and the step list (bottom): a live preview while editing,
    the actual run's progress while a run is shown."""
    edited = Signal()
    COLS = ("#", "Start", "Step", "How it ends", "SOC A/B after", "Outcome / result")

    def __init__(self):
        super().__init__()
        self.form = FormTab(SEQUENCE_FORM, "<b>When</b> things happen. Durations in minutes. "
                                           "The step list below regenerates as you type.")
        self.form.edited.connect(self.edited)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.RichText)
        self.table = QTableWidget(0, len(self.COLS))
        self.table.setHorizontalHeaderLabels(self.COLS)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        h = self.table.horizontalHeader()
        h.setSectionResizeMode(QHeaderView.ResizeToContents)
        h.setSectionResizeMode(3, QHeaderView.Stretch)
        bottom = QWidget()
        bl = QVBoxLayout(bottom)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.addWidget(self.summary)
        bl.addWidget(self.table)
        split = QSplitter(Qt.Vertical)
        split.addWidget(self.form)
        split.addWidget(bottom)
        split.setSizes([300, 500])
        QVBoxLayout(self).addWidget(split)

    def load(self, recipe: dict):
        self.form.load(recipe)

    def set_locked(self, locked: bool):
        self.form.set_locked(locked)

    def _fill(self, rows):
        self.table.setRowCount(len(rows))
        for r, cells in enumerate(rows):
            for c, text in enumerate(cells):
                self.table.setItem(r, c, QTableWidgetItem(str(text)))

    def show_plan(self, plan, error: str | None = None):
        if error:
            self.summary.setText(f"<span style='color:#dc3c3d'><b>Can't build the sequence:</b> {error}</span>")
            self._fill([])
            return
        rows = []
        for r in plan.rows:
            start = hm(r.start_min_s) if r.start_min_s == r.start_max_s else f"{hm(r.start_min_s)}–{hm(r.start_max_s)}"
            rows.append((r.idx, start, r.label, r.rule, f"{r.soc_A_after:.3f} / {r.soc_B_after:.3f}", ""))
        self._fill(rows)
        parts = [f"<b>{len(plan.rows)} steps · total {hm(plan.t_min)} to {hm(plan.t_max)} (h:mm)</b> · "
                 f"final net charge {plan.charge:+.2f} C"]
        parts += [f"<span style='color:#b07800'>⚠ WARNING: {w}</span>" for w in plan.warnings]
        parts += [f"<span style='color:#dc3c3d'>✖ PROBLEM (blocks Start): {p}</span>" for p in plan.problems]
        self.summary.setText("<br>".join(parts))

    def show_run(self, steps: list[dict], status: dict):
        active = status.get("step_idx")
        rows = []
        for s in steps:
            res = s.get("result") or {}
            started = s.get("started_run_s")
            outcome = s.get("outcome") or ("running" if s["idx"] == active and status.get("engine_state") == "RUNNING" else "")
            rows.append((s["idx"], hm(started) if started is not None else "", s["label"],
                         (s.get("params") or {}).get("rule", ""), "", f"{outcome}  {_result_text(s['kind'], res)}".strip()))
        self._fill(rows)
        for r, s in enumerate(steps):
            if s["idx"] == active and status.get("engine_state") == "RUNNING":
                for c in range(len(self.COLS)):
                    item = self.table.item(r, c)
                    item.setBackground(QBrush(QColor("#cce3fd")))
                    f = item.font()
                    f.setBold(True)
                    item.setFont(f)
                self.table.scrollToItem(self.table.item(r, 0), QAbstractItemView.PositionAtCenter)
        st = status.get("engine_state", "")
        out = status.get("outcome") or ""
        self.summary.setText(f"<b>Showing the run's own steps</b> ({st} {out}). "
                             f"Now: {status.get('step_label') or '–'} · {status.get('waiting_for') or ''}")


def _result_text(kind: str, res: dict) -> str:
    if not res:
        return ""
    if "error" in res:
        return res["error"]
    if kind == "equilibrate":
        return "stable" if res.get("stable") else "TIMED OUT"
    if kind == "constant_current" and "charge_C" in res:
        return f"{res['charge_C']:+.1f} C → Q {res.get('net_charge_C', 0):+.2f} C"
    if kind == "eis":
        if res.get("skipped"):
            return "skipped (OCV not stable)"
        if "hfr_ohm" in res:
            return f"HFR {1000 * res['hfr_ohm']:.1f} mΩ, R_pol {1000 * res['r_pol_ohm']:.1f} mΩ"
    if "dc_asr_ohm_cm2" in res and res["dc_asr_ohm_cm2"] is not None:
        return f"v2 DC ASR {res['dc_asr_ohm_cm2']:.2f} Ω·cm²"
    return ""


class MonitorTab(QWidget):
    """Stacked live plots (one y-axis each, shared time axis) and latest values."""
    LATEST = (("T_sideA_inlet_C", "A inlet", "°C", 3), ("T_sideA_outlet_C", "A outlet", "°C", 3),
              ("T_sideA_tank_C", "A tank", "°C", 3), ("T_sideB_inlet_C", "B inlet", "°C", 3),
              ("T_sideB_outlet_C", "B outlet", "°C", 3), ("T_sideB_tank_C", "B tank", "°C", 3),
              ("T_ambient_C", "Ambient", "°C", 3), ("dT_A_K", "ΔT A", "K", 4), ("dT_B_K", "ΔT B", "K", 4),
              ("V_agilent_V", "V Agilent", "V", 5), ("V_vsp_V", "V potentiostat", "V", 5),
              ("dV_mV", "V pot − Agilent", "mV", 2),
              ("I_A", "Current", "A", 4), ("Q_C", "Net charge", "C", 2), ("soc_A", "SOC A", "", 4),
              ("soc_B", "SOC B", "", 4), ("flow_A_ml_min", "Flow A", "mL/min", 3),
              ("flow_B_ml_min", "Flow B", "mL/min", 3))

    def __init__(self):
        super().__init__()
        pg.setConfigOptions(antialias=True, background="w", foreground="#4d4d4d")
        self.glw = pg.GraphicsLayoutWidget()
        self.plots, self.curves, self.regions = [], {}, []
        for k, panel in enumerate(PANELS):
            p = self.glw.addPlot(row=k, col=0, title=f"<b>{panel.title}</b>")
            p.showGrid(x=True, y=True, alpha=0.15)
            p.setLabel("left", panel.ylabel)
            p.setDownsampling(auto=True, mode="peak")
            p.setClipToView(True)
            p.getAxis("left").enableAutoSIPrefix(False)      # keep the units in the label honest
            p.getAxis("left").setWidth(60)
            if k < len(PANELS) - 1:
                p.getAxis("bottom").setStyle(showValues=False)
            legend = p.addLegend(offset=(-5, 5), labelTextSize="8pt", brush=pg.mkBrush(255, 255, 255, 210))
            if self.plots:
                p.setXLink(self.plots[0])
            ci = 0
            for key, label in panel.series:
                dashed = key in panel.dashed
                color = NEUTRAL if dashed else SERIES_COLORS[ci % len(SERIES_COLORS)]
                ci += 0 if dashed else 1
                pen = pg.mkPen(color, width=1.5, style=Qt.DashLine if dashed else Qt.SolidLine)
                self.curves[(k, key)] = p.plot([], [], pen=pen, name=label, connect="finite")
            self.plots.append(p)
            legend.setVisible(len(panel.series) > 1)
        self.plots[-1].setLabel("bottom", "Elapsed time [h]")
        self.values = {}
        box = QGroupBox("Latest scan")
        form = QFormLayout(box)
        mono = QFont("Consolas")
        mono.setStyleHint(QFont.Monospace)
        for key, label, unit, _ in self.LATEST:
            v = QLabel("–")
            v.setFont(mono)
            v.setAlignment(Qt.AlignRight)
            form.addRow(label + (f" [{unit}]" if unit else ""), v)
            self.values[key] = v
        self.stamp = QLabel("")
        form.addRow("Scan time", self.stamp)
        self.form, self.mono = form, mono          # extra channels get rows as they first appear
        box.setFixedWidth(250)
        lay = QHBoxLayout(self)
        lay.addWidget(self.glw, 1)
        lay.addWidget(box)
        self.clear()

    def clear(self):
        self.data = {"t": []}
        for c in self.curves.values():
            c.setData([], [])
        for p, r in self.regions:
            p.removeItem(r)
        self.regions = []
        for v in self.values.values():
            v.setText("–")

    def add_samples(self, rows: list[dict]):
        if not rows:
            return
        self.data["t"].extend(r["t_run_s"] / 3600 for r in rows)
        t = np.asarray(self.data["t"])
        # Each column is extended once, even when it's drawn on several panels (ambient is on
        # both side A and side B). Extending it once per curve made the arrays longer than t,
        # pyqtgraph raised, and the Latest scan box below never updated.
        for key in {key for _, key in self.curves}:
            self.data.setdefault(key, []).extend(np.nan if r.get(key) is None else r[key] for r in rows)
        for (k, key), curve in self.curves.items():
            y = np.asarray(self.data[key], dtype=float)
            curve.setData(t, y) if np.isfinite(y).any() else curve.setData([], [])
        last = dict(rows[-1])
        va, vv = last.get("V_agilent_V"), last.get("V_vsp_V")
        last["dV_mV"] = None if va is None or vv is None else 1000 * (vv - va)
        for key, _, _, nd in self.LATEST:
            v = last.get(key)
            self.values[key].setText("–" if v is None or not math.isfinite(v) else f"{v:.{nd}f}")
        for key, v in (last.get("aux") or {}).items():
            if key not in self.values:
                lab = QLabel("–")
                lab.setFont(self.mono)
                lab.setAlignment(Qt.AlignRight)
                unit = {"T": "°C", "R": "Ω", "V": "V"}.get(key[0], "")
                name = key[2:].rsplit("_", 1)[0].replace("_", " ")
                self.form.addRow(f"{name} [{unit}]", lab)
                self.values[key] = lab
            nd = 3 if key.startswith("T_") else (1 if key.startswith("R_") else 5)
            self.values[key].setText("–" if v is None or not math.isfinite(v) else f"{v:.{nd}f}")
        self.stamp.setText(datetime.fromtimestamp(last["t_unix"]).strftime("%H:%M:%S") if last.get("t_unix") else "")

    def set_current_regions(self, steps: list[dict], t_now_s: float):
        for p, r in self.regions:
            p.removeItem(r)
        self.regions = []
        for s in steps:
            if s["kind"] != "constant_current" or s.get("started_run_s") is None:
                continue
            i = (s.get("params") or {}).get("current_A") or 0
            end = s["ended_run_s"] if s.get("ended_run_s") is not None else t_now_s
            color = QColor(SHADE_NEGATIVE if i < 0 else SHADE_POSITIVE)
            color.setAlpha(150)
            for p in self.plots:
                r = pg.LinearRegionItem((s["started_run_s"] / 3600, end / 3600), movable=False,
                                        brush=color, pen=pg.mkPen(None))
                r.setZValue(-10)
                p.addItem(r)
                self.regions.append((p, r))


class LogTab(QWidget):
    COLS = ("Time", "Run time", "Level", "Kind", "Message")
    note_added = Signal(str)

    def __init__(self):
        super().__init__()
        self.filter = QComboBox()
        self.filter.addItems(["All", "Warnings and faults", "Notes"])
        self.filter.currentIndexChanged.connect(self._apply_filter)
        self.table = QTableWidget(0, len(self.COLS))
        self.table.setHorizontalHeaderLabels(self.COLS)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.note = QLineEdit()
        self.note.setPlaceholderText("Type a note (saved into the run with a timestamp), then Enter")
        self.note.returnPressed.connect(self._send_note)
        self.note_btn = QPushButton("Add note")
        self.note_btn.clicked.connect(self._send_note)
        top = QHBoxLayout()
        top.addWidget(QLabel("Show:"))
        top.addWidget(self.filter)
        top.addStretch(1)
        bottom = QHBoxLayout()
        bottom.addWidget(self.note, 1)
        bottom.addWidget(self.note_btn)
        lay = QVBoxLayout(self)
        lay.addLayout(top)
        lay.addWidget(self.table)
        lay.addLayout(bottom)
        self.set_notes_enabled(False)

    def set_notes_enabled(self, on: bool):
        self.note.setEnabled(on)
        self.note_btn.setEnabled(on)
        if not on:
            self.note.setPlaceholderText("Notes can be added while a run is going")
        else:
            self.note.setPlaceholderText("Type a note (saved into the run with a timestamp), then Enter")

    def _send_note(self):
        text = self.note.text().strip()
        if text:
            self.note_added.emit(text)
            self.note.clear()

    def clear(self):
        self.table.setRowCount(0)

    def add_events(self, events: list[dict]):
        for e in events:
            r = self.table.rowCount()
            self.table.insertRow(r)
            when = datetime.fromtimestamp(e["t_unix"]).strftime("%m-%d %H:%M:%S") if e.get("t_unix") else ""
            cells = (when, hms(e.get("t_run_s")), e["level"], e["kind"], e["message"])
            for c, text in enumerate(cells):
                item = QTableWidgetItem(str(text))
                if c == 2 and e["level"] in LEVEL_COLORS:
                    item.setBackground(QBrush(QColor(LEVEL_COLORS[e["level"]])))
                self.table.setItem(r, c, item)
            self._apply_row(r)
        if events:
            self.table.scrollToBottom()

    def _apply_row(self, r):
        level = self.table.item(r, 2).text()
        mode = self.filter.currentIndex()
        hide = (mode == 1 and level not in ("WARN", "FAULT")) or (mode == 2 and level != "NOTE")
        self.table.setRowHidden(r, hide)

    def _apply_filter(self):
        for r in range(self.table.rowCount()):
            self._apply_row(r)
