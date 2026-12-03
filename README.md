# DAQ v3: electrochemical cell bench

Stage 1 of the v3 rebuild: core, fake instruments, database, engine and a command-line runner.
No GUI and no real instrument drivers yet. Design and dependencies live in the
"Brayton Electrochemical Cycle" project docs (`daq-v3-design.md`, `daq-v3-dependencies.md`).

## Quick start (any computer, no hardware)

```bash
conda env create -f environment.yml      # once
conda activate daq3
pytest                                   # 18 tests, about 3 s

python -m daq3 plan --recipe recipes/flow_sweep_draft8.toml        # the Sequence tab, as text
python -m daq3 run  --recipe recipes/quick_check.toml --fake --speed 200
python -m daq3 status runs/<run folder>
```

`--speed` is simulated seconds per real second (`0` = flat out; the full 22 h draft8 recipe takes about 7 s).
Ctrl+C during a run sends ABORT: current off, then pumps off.

## Where things live

Imports only point **down** this list. `lint-imports` (also run by `pytest`) fails if anything imports upward.

| Layer | Folder | What's in it |
|---|---|---|
| apps | `src/daq3/apps/` | `cli.py` now; control GUI, web viewer and report later. Sends commands to the engine, reads the database. |
| engine | `src/daq3/engine/` | `engine.py` runs a whole experiment; `steps.py` holds the step types; `templates.py` turns a recipe into steps; `planning.py` previews them; `context.py` has `tick()`, the one place a scan happens; `safety.py`; `station.py` owns the instruments. |
| store | `src/daq3/store/` | `writer.py`: the only code that writes a run DB. `reader.py`: read-only access for everyone else. |
| drivers | `src/daq3/drivers/` | `interfaces.py` lists what each instrument must do; `fake.py` simulates the bench. Real drivers come in stage 4. |
| core | `src/daq3/core/` | Pure functions and frozen settings: `config.py`, `thermistor.py`, `pumps.py`, `electrochem.py`, `stats.py`, `eis.py`, `measurements.py`, `clock.py`, `display.py`. |

**Settings:** `station.toml` describes the bench (Admin tab). `recipes/*.toml` describe experiments (Test setup + Sequence tabs).

**Calibrations:**
- `calibration/temperature_calibration.csv` is the v2 file, byte-identical (SHA-256 `4dd6b3c2…`).
- `calibration/pump_calibration_mA.csv` was converted from `v2_pump_calibration.csv` by `tools/migrate_v2_pump_cal.py`. Pump B's conversion is exact. Pump A's is provisional until it's recalibrated on its current input.

## A run folder

```
runs/<name>_<date>_<time>/
  run.db        everything, written live (WAL mode, so read it any time)
  station.toml  recipe.toml        frozen copies
  samples.csv  events.csv  steps.csv  eis.csv  pot_points.csv   exported at the end
```

To read a run in a notebook, even while it's running, on the same PC:

```python
import pandas as pd
from daq3.store import reader
con = reader.open_ro("runs/<run folder>")
samples = pd.read_sql("SELECT * FROM samples", con)
```

## Status

- [x] Stage 1: core, fake instruments, store, engine, CLI, tests
- [ ] Stage 2: post-run report (figures, pulses.csv, EIS fits, run comparison)
- [ ] Stage 3: control GUI (PySide6 + pyqtgraph), NiceGUI viewer
- [ ] Stage 4: real drivers (Agilent 34972A → cDAQ current output → VSP-300)
