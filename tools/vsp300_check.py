"""Standalone VSP-300 check: can Python find, connect to, and command the potentiostat?

Uses BioLogic's own Python wrapper (kbio), which ships with the EC-Lab Development
Package (OEM). Nothing here uses the daq3 package, so it runs from any folder.

    python tools/vsp300_check.py                      # find the instrument, then OCV 10 s + CP at 0 A for 5 s
    python tools/vsp300_check.py --address 192.168.0.257 --channel 1
    python tools/vsp300_check.py --sdk "D:/EC-Lab Development Package" --no-cp

What it does, in order (it stops at the first failure and says which step failed):
  1. finds kbio + EClib64.dll under the Development Package folder
  2. lists the instruments it can see (USB and Ethernet)
  3. connects, prints model / channels / firmware
  4. loads the OEM firmware on the channel (EC-Lab must be CLOSED; it can't share the instrument)
  5. runs OCV for 10 s and prints Ewe as it arrives      <- reads only, no current
  6. runs CP at exactly 0 A for 5 s and prints Ewe and I  <- commands a technique, still no current
  7. stops the channel and disconnects

Safe with the cell connected: no step applies any current.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path


def find(root: Path, name: str) -> Path | None:
    for dirpath, _, files in os.walk(root):
        if name in files:
            return Path(dirpath) / name
    return None


def step(n, text):
    print(f"\n[{n}] {text}", flush=True)


def decode(api, data, cols_by_tech):
    """GetData -> (state, rows). Each row is a dict with t (s), Ewe (V) and, for CP, I (A)."""
    current_values, data_info, record = data
    rows = []
    names = cols_by_tech.get(data_info.NbCols)
    if names is None and data_info.NbRows:
        print(f"    (unexpected {data_info.NbCols} columns; raw first row: {list(record[:data_info.NbCols])})")
        return current_values.State, rows
    for r in range(data_info.NbRows):
        raw = record[r * data_info.NbCols:(r + 1) * data_info.NbCols]
        row = dict(zip(names, raw))
        ticks = (row.pop("t_high") << 32) + row.pop("t_low")
        out = {"t": data_info.StartTime + ticks * current_values.TimeBase}
        for k in ("Ewe", "I"):
            if k in row:
                out[k] = api.ConvertNumericIntoSingle(row[k])
        rows.append(out)
    return current_values.State, rows


def run_technique(api, id_, ch, ecc_file, parms, cols_by_tech, label, max_s):
    api.LoadTechnique(id_, ch, str(ecc_file), parms, first=True, last=True, display=False)
    api.StartChannel(id_, ch)
    t0, n = time.monotonic(), 0
    while time.monotonic() - t0 < max_s:
        time.sleep(1.0)
        state, rows = decode(api, api.GetData(id_, ch), cols_by_tech)
        for row in rows:
            n += 1
            extra = f"   I = {row['I'] * 1000:+.4f} mA" if "I" in row else ""
            print(f"    {label}  t = {row['t']:7.2f} s   Ewe = {row['Ewe'] * 1000:+9.3f} mV{extra}")
        if state == 0 and time.monotonic() - t0 > 2:          # 0 = STOP: the technique finished
            break
    api.StopChannel(id_, ch)
    if n == 0:
        raise RuntimeError(f"{label}: the technique ran but returned no data points")
    print(f"    {label}: {n} points received")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sdk", default=r"C:\EC-Lab Development Package",
                    help="EC-Lab Development Package install folder")
    ap.add_argument("--address", help="e.g. USB0 or the instrument's IP; default: first one found")
    ap.add_argument("--channel", type=int, default=1)
    ap.add_argument("--no-cp", action="store_true", help="skip the 0 A chronopotentiometry step")
    a = ap.parse_args()

    step(1, f"Looking for kbio and the DLLs under {a.sdk}")
    root = Path(a.sdk)
    if not root.exists():
        print("    Folder not found. Install the EC-Lab Development Package, or pass --sdk <its folder>.")
        return 1
    api_py = find(root, "kbio_api.py")
    eclib = find(root, "EClib64.dll" if sys.maxsize > 2**32 else "EClib.dll")
    blfind = find(root, "blfind64.dll" if sys.maxsize > 2**32 else "blfind.dll")
    if not (api_py and eclib):
        print(f"    kbio_api.py: {api_py}\n    EClib dll:   {eclib}\n    Missing one of these.")
        return 1
    sys.path.insert(0, str(api_py.parent.parent))         # the folder that contains kbio/
    from kbio.kbio_api import KBIO_api
    from kbio.kbio_tech import ECC_parm, make_ecc_parm, make_ecc_parms
    from kbio.kbio_types import VMP3_FAMILY
    print(f"    kbio:  {api_py.parent}\n    EClib: {eclib}")
    try:
        api = KBIO_api(str(eclib), str(blfind)) if blfind else KBIO_api(str(eclib))
    except TypeError:
        api = KBIO_api(str(eclib))
    print(f"    library version: {api.GetLibVersion()}")

    step(2, "Instruments visible to this PC")
    found = []
    try:
        for d in api.FindEChemDev():
            print(f"    {d}")
            found.append(d)
    except Exception as e:
        print(f"    (search failed: {e}; continuing with --address)")
    address = a.address or (found[0].address if found else None)
    if not address:
        print("    Nothing found. Check the cable/power, or pass --address. Over Ethernet the PC's network\n"
              "    adapter must be on the instrument's subnet; USB (address USB0) avoids that.")
        return 1

    step(3, f"Connecting to {address}")
    id_, info = api.Connect(address, 5)
    print(f"    model {info.model}, {info.NumberOfChannels} channels, firmware {info.FirmwareVersion}")
    ch = a.channel
    try:
        vmp3 = info.model in VMP3_FAMILY
        lib = eclib.parent
        firmware, fpga = ("kernel.bin", "Vmp_ii_0437_a6.xlx") if vmp3 else ("kernel4.bin", "Vmp_iv_0395_aa.xlx")
        suffix = "" if vmp3 else "4"

        step(4, f"Loading OEM firmware on channel {ch} (EC-Lab must be closed)")
        fw, fp = find(lib, firmware) or find(root, firmware), find(lib, fpga) or find(root, fpga)
        if not fw or not fp:
            print(f"    Couldn't find {firmware} / {fpga} under {root}")
            return 1
        api.LoadFirmware(id_, api.channel_map({ch}), firmware=str(fw), fpga=str(fp), force=True)
        ci = api.GetChannelInfo(id_, ch)
        print(f"    {ci}".replace("\n", "\n    "))

        ocv_ecc = find(lib, f"ocv{suffix}.ecc") or find(root, f"ocv{suffix}.ecc")
        cp_ecc = find(lib, f"cp{suffix}.ecc") or find(root, f"cp{suffix}.ecc")
        # SP-300-family columns: OCV = t_high, t_low, Ewe ; CP = t_high, t_low, Ewe, I, cycle
        cols = {3: ["t_high", "t_low", "Ewe"], 4: ["t_high", "t_low", "Ewe", "Ece"],
                5: ["t_high", "t_low", "Ewe", "I", "cycle"]}

        step(5, "OCV for 10 s (no current)")
        p = lambda name, typ, val: make_ecc_parm(api, ECC_parm(name, typ), val)   # noqa: E731
        ocv = make_ecc_parms(api, p("Rest_time_T", float, 10.0), p("Record_every_dT", float, 1.0),
                             p("Record_every_dE", float, 1.0), p("E_Range", int, 0))   # E range 0 = +/-2.5 V
        run_technique(api, id_, ch, ocv_ecc, ocv, cols, "OCV", 20)

        if not a.no_cp:
            step(6, "CP at 0 A for 5 s (a commanded technique, still no current)")
            cp = make_ecc_parms(api, p("Current_step", float, 0.0), p("vs_initial", bool, False),
                                p("Duration_step", float, 5.0), p("Step_number", int, 0),
                                p("Record_every_dT", float, 0.5), p("Record_every_dE", float, 1.0),
                                p("N_Cycles", int, 0), p("I_Range", int, 8), p("E_Range", int, 0))  # 8 = 10 mA range
            run_technique(api, id_, ch, cp_ecc, cp, cols, "CP ", 15)
    finally:
        step(7, "Stopping the channel and disconnecting")
        try:
            api.StopChannel(id_, ch)
        except Exception as e:
            print(f"    stop: {e}")
        api.Disconnect(id_)
    print("\nAll steps passed: Python can find, connect to and command the VSP-300.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
