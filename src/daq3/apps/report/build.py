"""Builds the post-run report. See the package docstring for the file list."""
from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.lines import Line2D  # noqa: E402
from matplotlib.patches import Patch  # noqa: E402

from daq3.core.display import (FLOW_RAMP, GRID, NEUTRAL, PANELS, SERIES_COLORS, SHADE_NEGATIVE,  # noqa: E402
                               SHADE_POSITIVE, TEXT)
from daq3.core.eis_fit import fit_spectrum, hfr_at_25C, limiting_current_floor_A  # noqa: E402
from daq3.core.measurements import EisPoint  # noqa: E402
from daq3.core.pulses import Pulse, aligned, find_pulses, pulse_metrics  # noqa: E402
from daq3.store import reader  # noqa: E402

DPI = 150
STYLE = {
    "font.size": 9, "axes.titlesize": 10, "axes.titleweight": "bold", "axes.titlelocation": "left",
    "axes.edgecolor": "#bdbdbd", "axes.labelcolor": TEXT, "xtick.color": "#4d4d4d", "ytick.color": "#4d4d4d",
    "text.color": TEXT, "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.6,
    "axes.spines.top": False, "axes.spines.right": False, "legend.frameon": False, "lines.linewidth": 1.3,
    "axes.formatter.useoffset": False,
}
THERMAL_KEYS = ("inlet", "outlet", "tank")


@dataclass
class Run:
    folder: Path
    meta: dict
    status: dict
    steps: list
    samples: list
    spectra: dict
    area_cm2: float

    @property
    def name(self) -> str:
        return self.meta.get("name", self.folder.name)

    @property
    def imported(self) -> bool:
        return self.meta.get("mode") == "IMPORTED_V2"


def load_run(folder) -> Run:
    folder = Path(folder)
    if folder.name == "run.db":
        folder = folder.parent
    con = reader.open_ro(folder)
    try:
        meta = reader.meta(con)
        for k in ("area_cm2",):
            if k in meta:
                meta[k] = float(json.loads(meta[k])) if isinstance(meta[k], str) else meta[k]
        return Run(folder, meta, reader.status(con), reader.steps(con), reader.samples_since(con),
                   reader.eis_spectra(con), float(meta.get("area_cm2", 64.0)))
    finally:
        con.close()


# --------------------------------------------------------------------------- helpers

def _series(run: Run, key: str, scale: float = 1.0):
    """Time [h] and values; missing values stay NaN so lines break instead of bridging gaps."""
    xs = [r["t_run_s"] / 3600 for r in run.samples]
    ys = [(v * scale if v is not None and math.isfinite(v) else math.nan) for v in (r.get(key) for r in run.samples)]
    if all(math.isnan(y) for y in ys):
        return [], []
    return xs, ys


def _shade_current(ax, run: Run):
    for s in run.steps:
        if s["kind"] != "constant_current" or s.get("started_run_s") is None:
            continue
        i = (s.get("params") or {}).get("current_A") or 0
        end = s["ended_run_s"] if s.get("ended_run_s") is not None else run.samples[-1]["t_run_s"]
        ax.axvspan(s["started_run_s"] / 3600, end / 3600, color=SHADE_NEGATIVE if i < 0 else SHADE_POSITIVE,
                   lw=0, zorder=0)


def _flow_changes(run: Run, min_gap_frac: float = 0.03):
    """(time [h], (flow A, flow B)) at each flow change; a change superseded within
    3 % of the run length (e.g. 0 then 8 mL/min at start-up) is dropped so labels don't collide."""
    out, last = [], None
    for r in run.samples:
        f = (r.get("flow_A_ml_min"), r.get("flow_B_ml_min"))
        if f != last and f[0] is not None and math.isfinite(f[0]):
            out.append((r["t_run_s"] / 3600, f))
            last = f
    span = (run.samples[-1]["t_run_s"] / 3600) if run.samples else 1.0
    return [c for k, c in enumerate(out) if k + 1 == len(out) or out[k + 1][0] - c[0] > min_gap_frac * span]


def _flow_colors(pulses: list[Pulse]) -> dict:
    flows = sorted({p.flow_A for p in pulses if math.isfinite(p.flow_A)})
    if len(flows) <= 1:
        return {f: SERIES_COLORS[0] for f in flows}
    idx = [round(k * (len(FLOW_RAMP) - 1) / (len(flows) - 1)) for k in range(len(flows))]
    return {f: FLOW_RAMP[i] for f, i in zip(flows, idx)}


def _save(fig, path: Path):
    fig.savefig(path, dpi=DPI, bbox_inches="tight", facecolor="white")
    plt.close(fig)


def _fmt(v, nd=4):
    return "" if v is None or (isinstance(v, float) and not math.isfinite(v)) else (
        f"{v:.{nd}g}" if isinstance(v, float) else v)


# --------------------------------------------------------------------------- figures

def fig_overview(run: Run, out: Path):
    with plt.rc_context(STYLE):
        fig, axes = plt.subplots(len(PANELS), 1, sharex=True, figsize=(11, 2.1 * len(PANELS)),
                                 layout="constrained")
        for ax, panel in zip(axes, PANELS):
            _shade_current(ax, run)
            k = 0
            for key, label in panel.series:
                xs, ys = _series(run, key)
                if not xs:
                    continue
                if key == "V_vsp_V" and run.imported:
                    label = "Keithley source (incl. leads)"
                dashed = key in panel.dashed
                color = NEUTRAL if dashed else SERIES_COLORS[k % len(SERIES_COLORS)]
                k += 0 if dashed else 1
                ax.plot(xs, ys, color=color, ls="--" if dashed else "-", lw=1.0 if dashed else 1.3, label=label)
            ax.set_title(panel.title)
            ax.set_ylabel(panel.ylabel)
            if len(ax.get_lines()) > 1:
                ax.legend(loc="upper left", bbox_to_anchor=(1.0, 1.0), fontsize=8)
        top = axes[0]
        for t, (fa, fb) in _flow_changes(run):
            for ax in axes:
                ax.axvline(t, color=NEUTRAL, ls=":", lw=0.9, zorder=1)
            label = f"{fa:g} mL/min" if fa == fb else f"{fa:g}/{fb:g} mL/min"
            top.annotate(label, (t, 1.0), xycoords=("data", "axes fraction"), xytext=(3, -2),
                         textcoords="offset points", va="top", fontsize=8, color=NEUTRAL)
        for s in run.steps:
            if s["kind"] == "equilibrate" and s.get("result") and s["result"].get("stable") is False:
                for ax in axes:
                    ax.axvline(s["ended_run_s"] / 3600, color="#dc3c3d", lw=0.9, ls="-.", zorder=1)
                top.annotate("equilibrium timeout", (s["ended_run_s"] / 3600, 0.02),
                             xycoords=("data", "axes fraction"), fontsize=7, color="#dc3c3d", rotation=90)
        axes[-1].set_xlabel("Elapsed time [h]")
        handles = [Patch(color=SHADE_NEGATIVE, label="Current on, negative"),
                   Patch(color=SHADE_POSITIVE, label="Current on, positive")]
        fig.legend(handles=handles, loc="outside upper right", ncols=2, fontsize=8)
        fig.suptitle(f"{run.name}  ·  {run.status.get('outcome') or run.status.get('engine_state')}  ·  "
                     f"{run.meta.get('started_local', '')[:16].replace('T', ' ')}", x=0.01, ha="left", fontsize=11, weight="bold")
        _save(fig, out / "overview.png")


def _pulse_style(p: Pulse, colors):
    return dict(color=colors.get(p.flow_A, SERIES_COLORS[0]), ls="-" if p.current_A < 0 else "--")


def _pulse_legend(ax, pulses, colors):
    handles = [Line2D([], [], label=p.tag, **_pulse_style(p, colors)) for p in pulses]
    handles.append(Patch(color="#ededed", label="Current on"))
    ax.legend(handles=handles, loc="upper left", bbox_to_anchor=(1.0, 1.0), fontsize=8)


def _shade_pulses(ax, pulses):
    for d in sorted({round(p.duration_s / 60, 1) for p in pulses}):
        ax.axvspan(0, d, color="#ededed", lw=0, zorder=0)
    ax.axvline(0, color=NEUTRAL, lw=0.8)
    ax.axhline(0, color=NEUTRAL, lw=0.6)


def fig_pulses_dT(run: Run, pulses: list[Pulse], out: Path):
    colors = _flow_colors(pulses)
    with plt.rc_context(STYLE):
        fig, axes = plt.subplots(1, 2, sharey=True, figsize=(11, 4), layout="constrained")
        for ax, side in zip(axes, ("A", "B")):
            _shade_pulses(ax, pulses)
            for p in pulses:
                xs, ys, _ = aligned(run.samples, p, f"dT_{side}_K")
                ax.plot(xs, [y * 1000 for y in ys], **_pulse_style(p, colors))
            ax.set_title(f"Side {side}: outlet − inlet, change from pre-onset baseline")
            ax.set_xlabel("Minutes since current onset")
        axes[0].set_ylabel("ΔT − baseline [mK]")
        _pulse_legend(axes[1], pulses, colors)
        fig.suptitle(f"{run.name}: pulse-aligned ΔT", x=0.01, ha="left", fontsize=11, weight="bold")
        _save(fig, out / "pulses_dT.png")


def fig_pulses_abs(run: Run, pulses: list[Pulse], side: str, out: Path):
    colors = _flow_colors(pulses)
    with plt.rc_context(STYLE):
        fig, axes = plt.subplots(1, 3, sharey=True, figsize=(12, 3.8), layout="constrained")
        for ax, loc in zip(axes, THERMAL_KEYS):
            _shade_pulses(ax, pulses)
            for p in pulses:
                xs, ys, _ = aligned(run.samples, p, f"T_side{side}_{loc}_C")
                ax.plot(xs, [y * 1000 for y in ys], **_pulse_style(p, colors))
            ax.set_title(f"Side {side} {loc}")
            ax.set_xlabel("Minutes since current onset")
        axes[0].set_ylabel("T − value before onset [mK]")
        _pulse_legend(axes[2], pulses, colors)
        fig.suptitle(f"{run.name}: side {side} temperatures around each pulse", x=0.01, ha="left",
                     fontsize=11, weight="bold")
        _save(fig, out / f"pulses_abs_{side}.png")


# --------------------------------------------------------------------------- EIS

def eis_rows(run: Run, pulses: list[Pulse]) -> list[dict]:
    rows = []
    first_hfr25 = None
    for s in run.steps:
        if s["kind"] != "eis" or s["idx"] not in run.spectra:
            continue
        res = s.get("result") or {}
        spec = [EisPoint(p["freq_Hz"], p["re_ohm"], p["im_ohm"]) for p in run.spectra[s["idx"]]]
        hfr, r_tot, cell_T = res.get("hfr_ohm", math.nan), res.get("r_total_ohm", math.nan), res.get("cell_T_C", 25.0)
        row = {"step_idx": s["idx"], "label": s["label"], "t_h": s["ended_run_s"] / 3600,
               "flow_A_ml_min": res.get("flow_A_ml_min"), "soc_A": res.get("soc_A"), "soc_B": res.get("soc_B"),
               "cell_T_C": cell_T, "hfr_ohm": hfr, "asr_ohm_cm2": hfr * run.area_cm2,
               "hfr_25C_ohm_cm2": hfr_at_25C(hfr, cell_T) * run.area_cm2,
               "r_total_ohm": r_tot, "r_pol_ohm": r_tot - hfr}
        fit = fit_spectrum(spec, hfr, r_tot)
        row.update({f"fit_{k}": v for k, v in fit.params.items()})
        row.update(fit_ok=fit.ok, fit_rel_rms=fit.rel_rms, fit_message=fit.message)
        if fit.params:
            ilim = limiting_current_floor_A(fit.params["Rmt"], cell_T)
            nxt = next((p for p in pulses if p.onset_s > s["ended_run_s"]), None)
            i_op = abs(nxt.current_A) if nxt else math.nan
            row.update(i_lim_floor_A=ilim, starvation_margin=i_op / ilim if ilim else math.nan)
            if nxt and "R_app_end_ohm_cm2" in nxt.metrics:
                row["dc_over_eis_ratio"] = nxt.metrics["R_app_end_ohm_cm2"] / run.area_cm2 / r_tot
        if first_hfr25 is None:
            first_hfr25 = row["hfr_25C_ohm_cm2"]
        row["hfr_25C_change_pct"] = 100 * (row["hfr_25C_ohm_cm2"] / first_hfr25 - 1)
        rows.append(row)
    return rows


def fig_eis(run: Run, rows: list[dict], out: Path):
    flows = sorted({r["flow_A_ml_min"] for r in rows if r["flow_A_ml_min"] is not None})
    ramp = {f: c for f, c in zip(flows, [FLOW_RAMP[round(k * (len(FLOW_RAMP) - 1) / max(len(flows) - 1, 1))]
                                         for k in range(len(flows))])} if len(flows) > 1 else \
        {f: SERIES_COLORS[0] for f in flows}
    with plt.rc_context(STYLE):
        fig, ax = plt.subplots(figsize=(6.5, 5), layout="constrained")
        for r in rows:
            spec = run.spectra[r["step_idx"]]
            ax.plot([p["re_ohm"] * 1000 for p in spec], [-p["im_ohm"] * 1000 for p in spec], marker="o", ms=3,
                    color=ramp.get(r["flow_A_ml_min"], SERIES_COLORS[0]), lw=1.0,
                    label=f"step {r['step_idx']} · {r['flow_A_ml_min']:g} mL/min")
        ax.set_aspect("equal", adjustable="datalim")
        ax.axhline(0, color=NEUTRAL, lw=0.6)
        ax.set_xlabel("Re Z [mΩ]")
        ax.set_ylabel("−Im Z [mΩ]")
        ax.set_title("Nyquist, every EIS sweep")
        ax.legend(loc="upper left", bbox_to_anchor=(1.0, 1.0), fontsize=8)
        _save(fig, out / "eis_nyquist.png")

        metrics = [("hfr_25C_ohm_cm2", "Ohmic ASR at 25 °C [Ω·cm²]", 1.0),
                   ("fit_Rct", "Charge transfer R_ct [mΩ]", 1000), ("fit_Rmt", "Mass transport R_mt [mΩ]", 1000),
                   ("starvation_margin", "I_op / I_lim floor (starvation margin)", 1.0)]
        fig, axes = plt.subplots(2, 2, figsize=(11, 6), layout="constrained", sharex=True)
        for ax, (key, title, scale) in zip(axes.flat, metrics):
            for f in flows or [None]:
                pts = [(r["t_h"], r.get(key, math.nan) * scale) for r in rows if r["flow_A_ml_min"] == f
                       and r.get(key) is not None and math.isfinite(r.get(key, math.nan))]
                if pts:
                    ax.plot(*zip(*pts), "o", ms=5, color=ramp.get(f, SERIES_COLORS[0]),
                            label=f"{f:g} mL/min" if f is not None else None)
            ax.set_title(title)
        for ax in axes[-1]:
            ax.set_xlabel("Elapsed time [h]")
        if flows:
            axes[0, 1].legend(loc="upper left", bbox_to_anchor=(1.0, 1.0), fontsize=8)
        fig.suptitle(f"{run.name}: EIS health trends (fits are full-cell; trends matter more than values)",
                     x=0.01, ha="left", fontsize=11, weight="bold")
        _save(fig, out / "eis_trends.png")


# --------------------------------------------------------------------------- tables

def _write_csv(path: Path, rows: list[dict]):
    if not rows:
        return
    keys = list(dict.fromkeys(k for r in rows for k in r))
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        for r in rows:
            w.writerow({k: _fmt(r.get(k), 6) for k in keys})


def pulse_rows(pulses: list[Pulse]) -> list[dict]:
    rows = []
    for p in pulses:
        rows.append({"pulse": p.number, "step_idx": p.step_idx, "label": p.label,
                     "onset_h": p.onset_s / 3600, "flow_A_ml_min": p.flow_A, "flow_B_ml_min": p.flow_B,
                     "current_A": p.current_A, "duration_s": p.duration_s,
                     "preceding_equilibrium_stable": p.preceding_stable, **p.metrics})
    return rows


def write_summary(run: Run, pulses, eis, out: Path, missing: list[str]):
    dur = run.samples[-1]["t_run_s"] / 3600 if run.samples else 0
    lines = [f"# {run.name}", "",
             f"- Run: `{run.folder.name}` ({run.meta.get('mode', '')})",
             f"- Outcome: **{run.status.get('outcome') or run.status.get('engine_state')}**, {dur:.2f} h, "
             f"{len(run.samples)} scans, {run.status.get('warning_count') or 0} warnings",
             f"- Cell area: {run.area_cm2:g} cm²", ""]
    if pulses:
        lines += ["## Pulses", "",
                  "| # | flow A/B (mL/min) | I (A) | min | ΔT_A plateau (mK) | ΔT_B plateau (mK) | t63 A / B (min) | R_app end (Ω·cm²) |",
                  "|---|---|---|---|---|---|---|---|"]
        for p in pulses:
            m = p.metrics
            t = "/".join("–" if not math.isfinite(m[f"t63_{s}_s"]) else f"{m[f't63_{s}_s'] / 60:.1f}" for s in "AB")
            lines.append(f"| {p.number} | {p.flow_A:g}/{p.flow_B:g} | {p.current_A:+.2f} | {p.duration_s / 60:.1f} | "
                         f"{1000 * m['plateau_dT_A_K']:+.0f} | {1000 * m['plateau_dT_B_K']:+.0f} | {t} | "
                         f"{m['R_app_end_ohm_cm2']:.2f} |")
        lines.append("")
    dc = [s for s in run.steps if (s.get("result") or {}).get("dc_asr_ohm_cm2") is not None]
    if dc:
        lines += ["## v2 DC ASR (20 s apparent, includes polarization)", ""]
        lines += [f"- {s['ended_run_s'] / 3600:.2f} h: {s['result']['dc_asr_ohm_cm2']:.2f} Ω·cm²" for s in dc]
        lines.append("")
    if eis:
        def num(v, scale=1.0, nd=2):
            return "–" if v is None or not math.isfinite(v) else f"{v * scale:.{nd}f}"
        lines += ["## EIS", "", "| step | flow | ASR 25 °C (Ω·cm²) | R_ct (mΩ) | R_mt (mΩ) | I_op / I_lim floor | fit |",
                  "|---|---|---|---|---|---|---|"]
        for r in eis:
            lines.append(f"| {r['step_idx']} | {r['flow_A_ml_min']:g} | {num(r['hfr_25C_ohm_cm2'])} | "
                         f"{num(r.get('fit_Rct'), 1000, 1)} | {num(r.get('fit_Rmt'), 1000, 1)} | "
                         f"{num(r.get('starvation_margin'))} | {r['fit_message']} |")
        lines += ["", "I_lim floor = RT/(2F·R_mt) is a conservative lower bound on the limiting current. "
                      "Below 1, the bound guarantees margin; above 1, it can't, so watch the trend "
                      "(rising with SOC drift or falling flow = approaching starvation). "
                      "R_ct and R_mt come from a full-cell fit: both electrodes' arcs add together.", ""]
    if missing:
        lines += ["## Not produced", ""] + [f"- {m}" for m in missing] + [""]
    lines += ["Figures: " + ", ".join(sorted(p.name for p in out.glob("*.png")))]
    (out / "summary.md").write_text("\n".join(lines), encoding="utf-8")


# --------------------------------------------------------------------------- entry points

def build_report(folder, min_pulse_s: float = 300.0) -> Path:
    run = load_run(folder)
    out = run.folder / "report"
    out.mkdir(exist_ok=True)
    missing = []
    if not run.samples:
        raise ValueError("Run has no samples yet")
    fig_overview(run, out)
    pulses = find_pulses(run.steps, run.samples, min_pulse_s)
    for p in pulses:
        p.metrics = pulse_metrics(run.samples, p, run.area_cm2)
    if pulses:
        fig_pulses_dT(run, pulses, out)
        fig_pulses_abs(run, pulses, "A", out)
        fig_pulses_abs(run, pulses, "B", out)
        _write_csv(out / "pulses.csv", pulse_rows(pulses))
    else:
        missing.append(f"pulse figures: no current pulse of at least {min_pulse_s:g} s")
    eis = eis_rows(run, pulses)
    if eis:
        fig_eis(run, eis, out)
        _write_csv(out / "eis_fits.csv", eis)
    else:
        missing.append("EIS figures: no EIS sweeps in this run" + (" (v2 runs have none)" if run.imported else ""))
    write_summary(run, pulses, eis, out, missing)
    return out


def compare_runs(folder_a, folder_b, out=None, min_pulse_s: float = 300.0) -> Path:
    """Overlay pulse-aligned traces of two runs, pairing pulses by flow and current sign in order."""
    runs = [load_run(folder_a), load_run(folder_b)]
    out = Path(out) if out else runs[0].folder.parent / f"compare_{runs[0].folder.name}__vs__{runs[1].folder.name}"
    out.mkdir(parents=True, exist_ok=True)
    pulses = []
    for run in runs:
        ps = find_pulses(run.steps, run.samples, min_pulse_s)
        for p in ps:
            p.metrics = pulse_metrics(run.samples, p, run.area_cm2)
        pulses.append(ps)
    pairs = []
    used = set()
    for pa in pulses[0]:
        for j, pb in enumerate(pulses[1]):
            if j not in used and pb.flow_A == pa.flow_A and math.copysign(1, pb.current_A) == math.copysign(1, pa.current_A):
                pairs.append((pa, pb))
                used.add(j)
                break
    if not pairs:
        raise ValueError("No pulses with matching flow and current sign in the two runs")
    run_colors = SERIES_COLORS[:2]
    with plt.rc_context(STYLE):
        panels = [("dT_{}_K", "outlet − inlet")] + [(f"T_side{{}}_{loc}_C", loc) for loc in THERMAL_KEYS]
        fig, axes = plt.subplots(2, 4, figsize=(15, 6.5), sharex=True, layout="constrained")
        for row, side in enumerate("AB"):
            for col, (key, title) in enumerate(panels):
                ax = axes[row, col]
                _shade_pulses(ax, [p for pair in pairs for p in pair])
                for pa, pb in pairs:
                    for k, (run, p) in enumerate(zip(runs, (pa, pb))):
                        xs, ys, _ = aligned(run.samples, p, key.format(side))
                        ax.plot(xs, [y * 1000 for y in ys], color=run_colors[k], ls="-" if p.current_A < 0 else "--")
                ax.set_title(f"Side {side} {title}")
                if col == 0:
                    ax.set_ylabel("change from pre-onset [mK]")
                if row == 1:
                    ax.set_xlabel("Minutes since current onset")
        handles = [Line2D([], [], color=run_colors[k], label=r.name) for k, r in enumerate(runs)]
        handles += [Line2D([], [], color=NEUTRAL, ls="-", label="negative current"),
                    Line2D([], [], color=NEUTRAL, ls="--", label="positive current"),
                    Patch(color="#ededed", label="Current on")]
        fig.legend(handles=handles, loc="outside upper right", ncols=3, fontsize=8)
        fig.suptitle("Pulse-aligned comparison", x=0.01, ha="left", fontsize=11, weight="bold")
        _save(fig, out / "compare_pulses.png")
    rows = []
    for pa, pb in pairs:
        row = {"flow_ml_min": pa.flow_A, "current_A": pa.current_A}
        for tag, p in (("A_run", pa), ("B_run", pb)):
            row.update({f"{tag}_pulse": p.number, **{f"{tag}_{k}": v for k, v in p.metrics.items()
                                                     if k.startswith(("plateau", "peak", "t63", "R_app"))}})
        rows.append(row)
    _write_csv(out / "compare_pulses.csv", rows)
    (out / "README.md").write_text(f"Run A: {runs[0].folder}\nRun B: {runs[1].folder}\n"
                                   f"Pulses paired by flow and current sign, in order: {len(pairs)} pairs.\n",
                                   encoding="utf-8")
    return out

