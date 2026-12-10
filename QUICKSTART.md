# Quickstart: run a flowrate study

For the lab PC (Windows). Everything below runs from the repo folder.

## 1. One-time setup

1. Install [Miniconda or Anaconda](https://docs.conda.io/), then in **Anaconda Prompt**:
   ```
   conda env create -f environment.yml
   conda init powershell        # so conda works in PowerShell / VS Code terminals
   ```
   In VS Code, pick the `daq3` interpreter (Ctrl+Shift+P → *Python: Select Interpreter*).
2. Install BioLogic's software from the `BioLogic/` folder: the EC-Lab Development Package
   (to `C:\EC-Lab Development Package`) and the USB driver.
3. Check `station.toml` (or the **Admin** tab in the GUI). It holds the instrument addresses and channels.
   The VSP-300 is on USB at `"USB0"`, current range `"booster"`, **bandwidth 3** (5 runs away on the booster).


## 2. Before each run

- **Close EC-Lab.** It holds the VSP-300 and daq3 can't connect while it's open.
- Booster cable: **P1 + S1 → working (+)**, **P2 + S2 + S3 → counter (−)**, ground unconnected.
- Open windows powershell or terminal
- Navigate to the folder containing the repository.  This is most easily done in terminal via:
  ```
  cd "C:\path_to_folder\ElectrochemicalCellDAQ"
  ```
- **Note the above path is a placeholder!  Input your specific path to the command, with quotation marks around it**
- Once this is complete, run:
   ```
   conda activate daq3
   ```
- **Confirm cell is connected fully before running instrument checks**
- Check each instrument (no data is saved; Ctrl+C stops safely):
  ```
  python -m daq3 check agilent                   # every channel reads, thermistors show sensible °C
  python -m daq3 check pumps --pump-mA 8 --seconds 15   # both pumps spin, then stop
  python -m daq3 check vsp                       # OCV only, no current
  ```
  Stop and ask if any check prints `FAILED`.

Optional rehearsal with simulated instruments: `python -m daq3 gui --fake --recipe recipes/flow_sweep_draft8.toml`.

## 3. Run the flowrate study in the GUI

```
python -m daq3 gui --recipe recipes/flow_sweep_draft8.toml
```

1. **Save recipe as…** a new file (e.g. `recipes/<your name>_<date>.toml`) so the template stays untouched.
2. **Test setup** tab: run name and notes, cell area, electrolyte concentrations, volumes and starting SOC, and
   the experiment: cycles per column and EIS (`off` / `each_flow` / `each_cycle`). Below that is the
   **sweep table**: one column per step, run left to right, with rows for side A flow, side B flow (mL/min),
   current density (mA/cm²) and half-cycle length (minutes; leave blank to use the Sequence tab's
   *First-half duration*). Use **Add column** / **Remove column** / **Move** to edit it.
3. **Sequence** tab: timings in minutes. The step list below updates as you type and shows the total time
   (the default draft8 recipe is about 22–39 h). Anything marked **✖ PROBLEM** blocks Start; fix it first.
   For each column the study runs: set flows → equilibrate → EIS → first half (constant current) → rest →
   return to zero net charge → EIS.
4. **Save recipe**, then **Start run**. The window switches to **Live monitor**.
   The status bar shows the current step, what it's waiting for, and time remaining. The Live monitor is a
   3×2 grid: outlet − inlet ΔT (cell and jackets) | latest EIS, side A | side B temperatures, voltage | current.
   The **EIS history** tab shows every sweep so far (scroll down), plus HFR and R_pol over time.
5. Use the **Event log** to type notes into the run (they're timestamped and saved).

The run ends on its own (state **COMPLETE**) and the report is built automatically.

## 4. Where the data goes

Each run gets its own folder: `runs/<run name>_<date>_<time>/`

- `run.db`: everything, written live
- `samples.csv`, `events.csv`, `steps.csv`, `eis.csv`, `pot_points.csv`: exported when the run ends
- `report/`: plots, `pulses.csv` (one row per pulse), `eis_fits.csv`, `summary.md`
- `station.toml`, `recipe.toml`: frozen copies of the settings used

To look at an old or ongoing run: **Open run…** in the GUI, or `python -m daq3 status runs/<folder>`.
If the report is missing: `python -m daq3 report runs/<folder>`.

## 5. Stopping

- **ABORT** (red button) → confirm. Current goes off, then pumps go off. A run can't be resumed.
- Closing the window during a run asks, then aborts the same way.
- In a terminal command, **Ctrl+C** does the same.
- If the status shows **SHUTDOWN ERROR – CHECK HARDWARE** or **NO DATA – CHECK DAQ**, check the
  potentiostat and pumps by hand.

## Known caveats

- **Pump flow calibration is about 1 mA off** (seen at 8 mA commanded), so actual flows differ from the setpoints
  until the pumps are recalibrated (Manual tab → pump calibration).
- **The booster's current reading sits about 7 mA off the command** (0.7 % at 1 A). The return step ends on
  the *measured* charge, so it balances anyway and logs a warning with the offset. A booster calibration in
  EC-Lab would remove it.
- Thermistor calibration is `calibration/temperature_calibration.csv`, made with `tools/thermistor_cal.py`.
