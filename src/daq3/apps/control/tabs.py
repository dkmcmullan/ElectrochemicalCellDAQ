"""The tabs of the control window. Each tab only displays or edits; the window wires them up."""
from __future__ import annotations

import math
from datetime import datetime

import numpy as np
import pyqtgraph as pg
from pyqtgraph.parametertree import ParameterTree
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QFormLayout, QGridLayout, QGroupBox,
                               QHBoxLayout, QHeaderView, QLabel, QLineEdit, QPushButton, QScrollArea, QSizePolicy, QSplitter,
                               QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from daq3.apps.control.forms import SEQUENCE_FORM, SETUP_FORM, SWEEP_ROWS, build_tree, sweep_from_recipe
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
        lay.addWidget(self.tree_widget, 1)

    def load(self, recipe: dict):
        self.tree = build_tree(self.form, recipe)
        self.tree.sigTreeStateChanged.connect(lambda *_: self.edited.emit())
        self.tree_widget.setParameters(self.tree, showTop=False)

    def set_locked(self, locked: bool):
        self.tree_widget.setEnabled(not locked)


class SweepTable(QWidget):
    """The test matrix: three rows (side A flow, side B flow, current density), one column per step.
    The run goes through the columns left to right. Emits edited() on any change."""
    edited = Signal()

    def __init__(self):
        super().__init__()
        self.table = QTableWidget(len(SWEEP_ROWS), 0)
        self.table.setVerticalHeaderLabels([label for _, label in SWEEP_ROWS])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setMinimumSectionSize(70)
        self.table.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
        rows_h = sum(self.table.rowHeight(r) for r in range(len(SWEEP_ROWS)))
        self.table.setFixedHeight(rows_h + self.table.horizontalHeader().height() + 24)   # + scroll bar
        self.table.itemChanged.connect(lambda *_: self.edited.emit())
        self.add_btn = QPushButton("Add column")
        self.add_btn.setToolTip("Adds a column after the selected one (or at the end), copying it")
        self.add_btn.clicked.connect(self.add_column)
        self.del_btn = QPushButton("Remove column")
        self.del_btn.setToolTip("Removes the selected column (or the last one)")
        self.del_btn.clicked.connect(self.remove_column)
        self.left_btn = QPushButton("◀ Move")
        self.left_btn.clicked.connect(lambda: self.move_column(-1))
        self.right_btn = QPushButton("Move ▶")
        self.right_btn.clicked.connect(lambda: self.move_column(+1))
        buttons = QHBoxLayout()
        for b in (self.add_btn, self.del_btn, self.left_btn, self.right_btn):
            buttons.addWidget(b)
        buttons.addStretch(1)
        note = QLabel("<b>Sweep table.</b> One column per step; the run goes left to right. Each column runs "
                      "the full block (equilibrate, EIS if on, first half, rest, return) "
                      "<i>Cycles per column</i> times. Current density × active area sets the current. "
                      "<b>Half-cycle length is optional:</b> leave a cell blank to use the Sequence tab's "
                      "<i>First-half duration</i>.")
        note.setWordWrap(True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(note)
        lay.addWidget(self.table)
        lay.addLayout(buttons)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)

    def load(self, recipe: dict):
        rows = sweep_from_recipe(recipe)
        self.table.blockSignals(True)
        self.table.setColumnCount(max(len(r) for r in rows))
        for r, values in enumerate(rows):
            for c in range(self.table.columnCount()):
                v = values[c] if c < len(values) else None
                self.table.setItem(r, c, QTableWidgetItem("" if v is None else f"{v:g}"))
        self._renumber()
        self.table.blockSignals(False)

    def cells(self) -> list[list[str]]:
        return [[(self.table.item(r, c).text() if self.table.item(r, c) else "")
                 for c in range(self.table.columnCount())] for r in range(self.table.rowCount())]

    def _renumber(self):
        self.table.setHorizontalHeaderLabels([str(c + 1) for c in range(self.table.columnCount())])

    def _selected(self) -> int | None:
        c = self.table.currentColumn()
        return c if 0 <= c < self.table.columnCount() else None

    def add_column(self):
        sel = self._selected()
        src = sel if sel is not None else self.table.columnCount() - 1
        at = (sel + 1) if sel is not None else self.table.columnCount()
        self.table.blockSignals(True)
        self.table.insertColumn(at)
        for r in range(self.table.rowCount()):
            old = self.table.item(r, src) if src >= 0 else None      # src < at, so it did not shift
            self.table.setItem(r, at, QTableWidgetItem(old.text() if old else ""))
        self._renumber()
        self.table.blockSignals(False)
        self.table.setCurrentCell(0, at)
        self.edited.emit()

    def remove_column(self):
        if self.table.columnCount() <= 1:
            return
        sel = self._selected()
        self.table.removeColumn(sel if sel is not None else self.table.columnCount() - 1)
        self._renumber()
        self.edited.emit()

    def move_column(self, delta: int):
        c = self._selected()
        if c is None or not 0 <= c + delta < self.table.columnCount():
            return
        self.table.blockSignals(True)
        for r in range(self.table.rowCount()):
            a, b = self.table.takeItem(r, c), self.table.takeItem(r, c + delta)
            self.table.setItem(r, c, b)
            self.table.setItem(r, c + delta, a)
        self.table.blockSignals(False)
        self.table.setCurrentCell(self.table.currentRow(), c + delta)
        self.edited.emit()

    def set_locked(self, locked: bool):
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers if locked else
                                   QAbstractItemView.AllEditTriggers)
        for b in (self.add_btn, self.del_btn, self.left_btn, self.right_btn):
            b.setEnabled(not locked)


class SetupTab(FormTab):
    def __init__(self):
        super().__init__(SETUP_FORM, "<b>What</b> this experiment is. Saved in the recipe file; "
                                     "locked while a run is going.")
        self.sweep = SweepTable()
        self.sweep.edited.connect(self.edited)
        self.layout().addWidget(self.sweep)

    def load(self, recipe: dict):
        super().load(recipe)
        self.sweep.load(recipe)

    def set_locked(self, locked: bool):
        super().set_locked(locked)
        self.sweep.set_locked(locked)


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


# Live monitor layout: (row, col) -> panel. Time panels share one x axis; the EIS panel is a Nyquist plot.
JACKET_DT = "dT_jacket{}_K"          # computed here from the aux jacket channels: outlet − inlet


def _jacket_dts(aux: dict) -> dict:
    """Outlet − inlet for each water jacket logged as T_jacket<X>_in_C / T_jacket<X>_out_C."""
    out = {}
    for key, v_in in aux.items():
        if key.startswith("T_jacket") and key.endswith("_in_C"):
            side = key[len("T_jacket"):-len("_in_C")]
            v_out = aux.get(f"T_jacket{side}_out_C")
            if v_in is not None and v_out is not None:
                out[JACKET_DT.format(side)] = v_out - v_in
    return out


def _nyquist_plot(p: pg.PlotItem):
    p.showGrid(x=True, y=True, alpha=0.15)
    p.setLabel("bottom", "Re Z [mΩ]")
    p.setLabel("left", "−Im Z [mΩ]")
    for ax in ("left", "bottom"):
        p.getAxis(ax).enableAutoSIPrefix(False)
    p.setAspectLocked(True)
    p.addLine(y=0, pen=pg.mkPen(GRID_LINE, width=1))


def _nyquist_xy(spectrum: list[dict]):
    return (np.array([1000 * s["re_ohm"] for s in spectrum]), np.array([-1000 * s["im_ohm"] for s in spectrum]))


GRID_LINE = "#b3b3b3"
JACKET_TINTS = {"A": "#9cc6f5", "B": "#f9b99a"}     # light steps of the side A blue / side B orange


class MonitorTab(QWidget):
    """3×2 live plots (one y-axis each; time panels share the x axis) and the Latest scan values.

        Outlet − inlet ΔT (incl. jackets) | Latest EIS (Nyquist)
        Side A temperatures              | Side B temperatures
        Cell voltage                     | Current
    """
    LATEST = (("T_sideA_inlet_C", "A inlet", "°C", 3), ("T_sideA_outlet_C", "A outlet", "°C", 3),
              ("T_sideA_tank_C", "A tank", "°C", 3), ("T_sideB_inlet_C", "B inlet", "°C", 3),
              ("T_sideB_outlet_C", "B outlet", "°C", 3), ("T_sideB_tank_C", "B tank", "°C", 3),
              ("T_ambient_C", "Ambient", "°C", 3), ("dT_A_K", "ΔT A", "K", 4), ("dT_B_K", "ΔT B", "K", 4),
              ("V_agilent_V", "V Agilent", "V", 5), ("V_vsp_V", "V potentiostat", "V", 5),
              ("dV_mV", "V pot − Agilent", "mV", 2),
              ("I_A", "Current", "A", 4), ("Q_C", "Net charge", "C", 2), ("soc_A", "SOC A", "", 4),
              ("soc_B", "SOC B", "", 4), ("flow_A_ml_min", "Flow A", "mL/min", 3),
              ("flow_B_ml_min", "Flow B", "mL/min", 3))
    # (row, col, panel index in PANELS); the EIS panel sits at (0, 1)
    GRID = ((0, 0, 0), (1, 0, 1), (1, 1, 2), (2, 0, 3), (2, 1, 4))

    def __init__(self):
        super().__init__()
        pg.setConfigOptions(antialias=True, background="w", foreground="#4d4d4d")
        self.glw = pg.GraphicsLayoutWidget()
        self.plots, self.curves, self.regions = [], {}, []
        self.dt_plot = None
        for row, col, k in self.GRID:
            panel = PANELS[k]
            title = "Outlet − inlet (cell and jackets)" if k == 0 else panel.title
            p = self.glw.addPlot(row=row, col=col, title=f"<b>{title}</b>")
            p.showGrid(x=True, y=True, alpha=0.15)
            p.setLabel("left", panel.ylabel)
            p.setDownsampling(auto=True, mode="peak")
            p.setClipToView(True)
            p.getAxis("left").enableAutoSIPrefix(False)      # keep the units in the label honest
            p.getAxis("bottom").enableAutoSIPrefix(False)
            p.getAxis("left").setWidth(60)
            if row < 2:
                p.getAxis("bottom").setStyle(showValues=False)
            else:
                p.setLabel("bottom", "Elapsed time [h]")
            legend = p.addLegend(offset=(5, -5), labelTextSize="8pt", brush=pg.mkBrush(255, 255, 255, 210))
            if self.plots:
                p.setXLink(self.plots[0])
            ci = 0
            for key, label in panel.series:
                dashed = key in panel.dashed
                color = NEUTRAL if dashed else SERIES_COLORS[ci % len(SERIES_COLORS)]
                ci += 0 if dashed else 1
                width = 2.0 if k == 0 else 1.5             # ΔT cell lines sit bold over the light jacket lines
                pen = pg.mkPen(color, width=width, style=Qt.DashLine if dashed else Qt.SolidLine)
                self.curves[key, id(p)] = (p, p.plot([], [], pen=pen, name=label, connect="finite"))
            if k == 0:
                self.dt_plot = p
                legend.setVisible(True)
            else:
                legend.setVisible(len(panel.series) > 1)
            self.plots.append(p)
        self.eis_plot = self.glw.addPlot(row=0, col=1, title="<b>Latest EIS</b>")
        _nyquist_plot(self.eis_plot)
        self.eis_curve = self.eis_plot.plot([], [], pen=pg.mkPen(SERIES_COLORS[0], width=1.5), symbol="o",
                                            symbolSize=5, symbolBrush=SERIES_COLORS[0], symbolPen=None)
        for c in (0, 1):
            self.glw.ci.layout.setColumnStretchFactor(c, 1)   # two equal columns whatever the titles say
        self.eis_idx = None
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

    def _jacket_curve(self, key: str):
        """Jacket ΔT lines appear once their channels do: a light tint of their side's hue, thin, drawn
        under the cell lines. (Dashes vanish in noisy data; lightness and weight don't.)"""
        side = key[len("dT_jacket"):-len("_K")]
        color = JACKET_TINTS["B" if side.startswith("B") else "A"]
        curve = self.dt_plot.plot([], [], pen=pg.mkPen(color, width=1.0), name=f"Jacket {side}", connect="finite")
        curve.setZValue(-1)
        self.curves[key, id(self.dt_plot)] = (self.dt_plot, curve)

    def clear(self):
        self.data = {"t": []}
        for _, c in self.curves.values():
            c.setData([], [])
        for p, r in self.regions:
            p.removeItem(r)
        self.regions = []
        for v in self.values.values():
            v.setText("–")
        self.show_eis(None)

    def add_samples(self, rows: list[dict]):
        if not rows:
            return
        n0 = len(self.data["t"])
        self.data["t"].extend(r["t_run_s"] / 3600 for r in rows)
        t = np.asarray(self.data["t"])
        jackets = [_jacket_dts(r.get("aux") or {}) for r in rows]
        for key in sorted({k for j in jackets for k in j}):
            if (key, id(self.dt_plot)) not in self.curves:
                self._jacket_curve(key)
        # Each column is extended once, even when it's drawn on several panels (ambient is on
        # both side A and side B). Extending it once per curve made the arrays longer than t,
        # pyqtgraph raised, and the Latest scan box below never updated.
        for key in {key for key, _ in self.curves}:
            col = self.data.setdefault(key, [np.nan] * n0)          # a jacket line that appears later
            if key.startswith("dT_jacket"):
                col.extend(j.get(key, np.nan) for j in jackets)
            else:
                col.extend(np.nan if r.get(key) is None else r[key] for r in rows)
        for (key, _), (_, curve) in self.curves.items():
            y = np.asarray(self.data[key], dtype=float)
            curve.setData(t, y) if np.isfinite(y).any() else curve.setData([], [])
        last = dict(rows[-1])
        va, vv = last.get("V_agilent_V"), last.get("V_vsp_V")
        last["dV_mV"] = None if va is None or vv is None else 1000 * (vv - va)
        for key, _, _, nd in self.LATEST:
            v = last.get(key)
            self.values[key].setText("–" if v is None or not math.isfinite(v) else f"{v:.{nd}f}")
        aux = last.get("aux") or {}
        for key, v in aux.items():
            # Raw resistance is still logged, but only shown when there's no calibrated temperature for it.
            if key.startswith("R_") and f"T_{key[2:-len('_ohm')]}_C" in aux:
                continue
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

    def show_eis(self, entry: dict | None):
        """Draw the most recent sweep (an entry from RunFeed.eis_rows())."""
        if entry is None:
            self.eis_idx = None
            self.eis_curve.setData([], [])
            self.eis_plot.setTitle("<b>Latest EIS</b> (none yet)")
            return
        if entry["idx"] == self.eis_idx:
            return
        self.eis_idx = entry["idx"]
        self.eis_curve.setData(*_nyquist_xy(entry["spectrum"]))
        self.eis_plot.enableAutoRange()
        res = entry.get("result") or {}
        hfr = (f" · HFR {1000 * res['hfr_ohm']:.1f} mΩ · R_pol {1000 * res['r_pol_ohm']:.1f} mΩ"
               if "hfr_ohm" in res else "")
        self.eis_plot.setTitle(f"<b>Latest EIS</b> <span style='font-size:8pt'>t = {hms(entry.get('t_run_s'))}{hfr}"
                               f"<br>{entry.get('column') or entry['label']}</span>")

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


def eis_caption(entry: dict) -> str:
    res = entry.get("result") or {}
    when = hms(entry.get("t_run_s"))
    parts = [f"{entry['label']} · step {entry['idx']} · t = {when}"]
    if entry.get("column"):
        parts.append(entry["column"])
    elif res.get("flow_A_ml_min") is not None:
        parts.append(f"flow {res['flow_A_ml_min']:g}/{res['flow_B_ml_min']:g} mL/min")
    if "hfr_ohm" in res:
        parts.append(f"HFR {1000 * res['hfr_ohm']:.1f} mΩ · R_pol {1000 * res['r_pol_ohm']:.1f} mΩ")
    elif res.get("analysis_failed"):
        parts.append("analysis failed")
    return "<br>".join(parts)


class EisHistoryTab(QWidget):
    """Every EIS sweep so far: an HFR / R_pol trend on top, then a scrollable grid of Nyquist plots
    (oldest first) that share one scale, so a growing arc is visible at a glance."""
    PER_ROW = 3

    def __init__(self):
        super().__init__()
        self.trend = pg.PlotWidget(title="<b>Resistance over time</b>")
        self.trend.setFixedHeight(200)
        tp = self.trend.getPlotItem()
        tp.showGrid(x=True, y=True, alpha=0.15)
        tp.setLabel("left", "R [mΩ]")
        tp.setLabel("bottom", "Elapsed time [h]")
        tp.getAxis("left").enableAutoSIPrefix(False)
        tp.addLegend(offset=(5, -5), labelTextSize="8pt", brush=pg.mkBrush(255, 255, 255, 210))
        style = dict(symbol="o", symbolSize=8, symbolPen=pg.mkPen("w", width=1))
        self.hfr = tp.plot([], [], pen=pg.mkPen(SERIES_COLORS[0], width=2), symbolBrush=SERIES_COLORS[0],
                           name="HFR (ohmic)", **style)
        self.rpol = tp.plot([], [], pen=pg.mkPen(SERIES_COLORS[1], width=2), symbolBrush=SERIES_COLORS[1],
                            name="R_pol (low f − HFR)", **style)
        self.same_scale = QCheckBox("Same axes on every plot")
        self.same_scale.setChecked(True)
        self.same_scale.toggled.connect(self._apply_scale)
        self.count = QLabel("No EIS sweeps yet")
        top = QHBoxLayout()
        top.addWidget(self.count)
        top.addStretch(1)
        top.addWidget(self.same_scale)
        self.grid_widget = QWidget()
        self.grid = QGridLayout(self.grid_widget)
        self.grid.setAlignment(Qt.AlignTop)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setWidget(self.grid_widget)
        lay = QVBoxLayout(self)
        lay.addWidget(self.trend)
        lay.addLayout(top)
        lay.addWidget(self.scroll, 1)
        self.cards: dict[int, tuple[QWidget, pg.PlotItem, np.ndarray, np.ndarray]] = {}

    def clear(self):
        for card, *_ in self.cards.values():
            self.grid.removeWidget(card)
            card.deleteLater()
        self.cards = {}
        self.hfr.setData([], [])
        self.rpol.setData([], [])
        self.count.setText("No EIS sweeps yet")

    def show_sweeps(self, entries: list[dict]):
        for e in entries:
            if e["idx"] not in self.cards:
                self._add_card(e)
        pts = [(e["t_run_s"] / 3600, 1000 * e["result"]["hfr_ohm"], 1000 * e["result"]["r_pol_ohm"])
               for e in entries if e.get("t_run_s") is not None and "hfr_ohm" in (e.get("result") or {})]
        if pts:
            t, h, r = map(np.array, zip(*pts))
            self.hfr.setData(t, h)
            self.rpol.setData(t, r)
        n = len(self.cards)
        self.count.setText(f"{n} EIS sweep{'s' if n != 1 else ''}, oldest first" if n else "No EIS sweeps yet")
        self._apply_scale()

    def _add_card(self, e: dict):
        card = QWidget()
        v = QVBoxLayout(card)
        v.setContentsMargins(2, 2, 2, 2)
        cap = QLabel(eis_caption(e))
        cap.setWordWrap(True)
        cap.setTextFormat(Qt.RichText)
        pw = pg.PlotWidget()
        pw.setMinimumHeight(260)
        p = pw.getPlotItem()
        _nyquist_plot(p)
        x, y = _nyquist_xy(e["spectrum"])
        p.plot(x, y, pen=pg.mkPen(SERIES_COLORS[0], width=1.5), symbol="o", symbolSize=5,
               symbolBrush=SERIES_COLORS[0], symbolPen=None)
        v.addWidget(cap)
        v.addWidget(pw)
        k = len(self.cards)
        self.grid.addWidget(card, k // self.PER_ROW, k % self.PER_ROW)
        self.cards[e["idx"]] = (card, p, x, y)

    def _apply_scale(self):
        if not self.cards:
            return
        if not self.same_scale.isChecked():
            for _, p, _, _ in self.cards.values():
                p.setAspectLocked(True)
                p.enableAutoRange()
            return
        xs = np.concatenate([c[2] for c in self.cards.values()])
        ys = np.concatenate([c[3] for c in self.cards.values()])
        xs, ys = xs[np.isfinite(xs)], ys[np.isfinite(ys)]
        if not len(xs):
            return
        x0, x1 = xs.min(), xs.max()
        y0, y1 = min(ys.min(), 0.0), ys.max()
        span = max(x1 - x0, y1 - y0, 1e-6) * 1.08
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        for _, p, _, _ in self.cards.values():
            p.setAspectLocked(True)
            p.setRange(xRange=(cx - span / 2, cx + span / 2), yRange=(cy - span / 2, cy + span / 2), padding=0)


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
