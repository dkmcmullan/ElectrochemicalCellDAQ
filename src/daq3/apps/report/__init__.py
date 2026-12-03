"""Post-run report: figures + tables from a run database (read-only).

    python -m daq3 report  RUN_FOLDER
    python -m daq3 compare RUN_A RUN_B [--out FOLDER]

Writes RUN_FOLDER/report/:
  overview.png         whole run, current-on periods shaded
  pulses_dT.png        outlet − inlet for every current pulse, aligned to onset, baseline removed
  pulses_abs_A.png     inlet / outlet / tank on side A, aligned to onset, onset value removed
  pulses_abs_B.png     same for side B
  eis_nyquist.png      every EIS sweep (v3 runs only)
  eis_trends.png       ohmic / charge-transfer / mass-transport resistance and health metrics over the run
  pulses.csv           one row per pulse (replaces v2's summary.csv)
  eis_fits.csv         one row per EIS sweep
  summary.md           headline numbers and warnings

Works on a run that is still in progress, and on v2 runs converted with import-v2.
"""
from daq3.apps.report.build import build_report, compare_runs

__all__ = ["build_report", "compare_runs"]
