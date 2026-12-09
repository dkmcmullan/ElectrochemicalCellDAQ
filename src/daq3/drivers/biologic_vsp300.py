"""BioLogic VSP-300 (+ booster) through BioLogic's own Python wrapper, kbio.

kbio ships with the EC-Lab Development Package (OEM), not on PyPI. This driver
finds it under station.toml's vsp300_sdk_path. EC-Lab must be closed while
daq3 runs: the Development Package loads its own firmware on the channel.

One technique at a time, as the interface asks:
  OCV  -> ocv4.ecc       columns t_high, t_low, Ewe
  CP   -> cplimit4.ecc   columns t_high, t_low, Ewe, I, cycle; the instrument
                         enforces the duration AND the Ewe limits (survives a Python crash)
  PEIS -> peis4.ecc      process 0: t_high, t_low, <Ewe>, <I>;  process 1: freq, |Ewe|, |I|, Phase_Zwe, ...
("4" files are the SP-300 family; VMP3-family boards use the files without it.)

Time: each technique's own clock (StartTime + ticks * TimeBase) is mapped onto
the engine clock at the moment StartChannel returns.
"""
from __future__ import annotations

import cmath
import math
import os
import sys
from pathlib import Path

from daq3.core.config import current_range_problem
from daq3.core.measurements import EisPoint, PotPoint

I_RANGES = {"10mA": 8, "100mA": 9, "1A": 10, "booster": 11}
E_RANGE_2V5 = 0
E_RANGE_V = 2.5
OCV_MAX_S = 864_000.0        # 10 days; longer OCV requests are capped
STATE_STOP = 0


def _find(root: Path, name: str) -> Path | None:
    for dirpath, _, files in os.walk(root):
        if name in files:
            return Path(dirpath) / name
    return None


def limit_test_config(sign: str) -> int:
    """BioLogic limit-test code for an Ewe limit: active + OR + (max -> +4)."""
    return 1 + (4 if sign == "max" else 0)


def decode_rows(api, current_values, data_info, record, columns: list[str]) -> list[dict]:
    """Raw GetData record -> rows of named values. t is the technique's own time (s)."""
    rows = []
    n = data_info.NbCols
    for r in range(data_info.NbRows):
        raw = list(record[r * n:(r + 1) * n])
        row = {}
        ticks = 0
        for name, v in zip(columns, raw):
            if name == "t_high":
                ticks += int(v) << 32
            elif name == "t_low":
                ticks += int(v)
            elif name in ("cycle", "Irange"):
                row[name] = int(v)
            elif name:
                row[name] = api.ConvertNumericIntoSingle(v)
        if "t_low" in columns:
            row["t"] = data_info.StartTime + ticks * current_values.TimeBase
        rows.append(row)
    return rows


PEIS_FREQ_COLUMNS = ["freq", "abs_Ewe", "abs_I", "phase_Zwe"]      # the rest of the row is not used


class VSP300:
    def __init__(self, address: str, channel: int, sdk_path: str, clock, i_range: str = "booster",
                 record_dt_s: float = 1.0, bandwidth: int = 3):
        self.address, self.ch = address, channel
        self.sdk = Path(sdk_path)
        self.clock = clock
        self.i_range = I_RANGES[i_range]
        self.i_range_name = i_range
        self.record_dt_s = record_dt_s
        self.bandwidth = int(bandwidth)
        self.api = None
        self.id_ = None
        self.suffix = "4"
        self._tech: dict | None = None
        self._tech_id = 0
        self._spectrum: list[EisPoint] = []
        self._pending: list[PotPoint] = []      # points read early (by stop_reason/spectrum), returned by poll

    # ---- setup
    def _load_kbio(self):
        api_py = _find(self.sdk, "kbio_api.py")
        big = sys.maxsize > 2 ** 32
        eclib = _find(self.sdk, "EClib64.dll" if big else "EClib.dll")
        blfind = _find(self.sdk, "blfind64.dll" if big else "blfind.dll")
        if not (api_py and eclib):
            raise RuntimeError(f"EC-Lab Development Package not found under {self.sdk} "
                               f"(need kbio/kbio_api.py and EClib64.dll); set vsp300_sdk_path in station.toml")
        if str(api_py.parent.parent) not in sys.path:
            sys.path.insert(0, str(api_py.parent.parent))
        from kbio.kbio_api import KBIO_api
        from kbio.kbio_tech import ECC_parm, make_ecc_parm, make_ecc_parms
        from kbio.kbio_types import VMP3_FAMILY
        self._ECC_parm, self._make_parm, self._make_parms = ECC_parm, make_ecc_parm, make_ecc_parms
        self._vmp3_family = VMP3_FAMILY
        self._lib = eclib.parent
        try:
            return KBIO_api(str(eclib), str(blfind)) if blfind else KBIO_api(str(eclib))
        except TypeError:                       # older kbio: one argument
            return KBIO_api(str(eclib))

    def _file(self, name: str) -> str:
        p = _find(self._lib, name) or _find(self.sdk, name)
        if p is None:
            raise RuntimeError(f"{name} not found under {self.sdk}")
        return str(p)

    def connect(self) -> dict:
        if self.address in ("", "TBD"):
            raise RuntimeError("Set vsp300_address in station.toml (USB0 or the instrument's IP), "
                               "or set potentiostat = \"none\" to run without it")
        self.api = self._load_kbio()
        self.id_, info = self.api.Connect(self.address, 5)
        vmp3 = info.model in self._vmp3_family
        self.suffix = "" if vmp3 else "4"
        firmware, fpga = ("kernel.bin", "Vmp_ii_0437_a6.xlx") if vmp3 else ("kernel4.bin", "Vmp_iv_0395_aa.xlx")
        self.api.LoadFirmware(self.id_, self.api.channel_map({self.ch}), firmware=self._file(firmware),
                              fpga=self._file(fpga), force=False)
        ci = self.api.GetChannelInfo(self.id_, self.ch)
        self.stop()
        return {"potentiostat": f"{info.model} at {self.address}, channel {self.ch}",
                "vsp300_library": str(self.api.GetLibVersion()),
                "vsp300_channel_info": str(ci)}

    # ---- techniques
    def _p(self, name: str, typ, value, index: int = 0):
        return self._make_parm(self.api, self._ECC_parm(name, typ), value, index)

    def _start(self, kind: str, ecc: str, parms, columns, **extra) -> None:
        self.stop()
        if self._tech:
            self._pending += self._read()            # keep the previous technique's last points
        self.api.LoadTechnique(self.id_, self.ch, self._file(f"{ecc}{self.suffix}.ecc"),
                               self._make_parms(self.api, *parms), first=True, last=True, display=False)
        self.api.StartChannel(self.id_, self.ch)
        self._tech_id += 1
        self._tech = dict(kind=kind, id=self._tech_id, t0=self.clock.now(), base=None, columns=columns,
                          stopped=False, last_t=0.0, last_ewe=math.nan, **extra)

    def start_ocv(self, max_s: float) -> None:
        cols = ["t_high", "t_low", "Ewe"] if self.suffix else ["t_high", "t_low", "Ewe", "Ece"]
        self._start("OCV", "ocv", [
            self._p("Rest_time_T", float, float(min(max_s, OCV_MAX_S))),
            self._p("Record_every_dT", float, self.record_dt_s),
            self._p("Record_every_dE", float, 1.0),
            self._p("E_Range", int, E_RANGE_2V5),
            self._p("Bandwidth", int, self.bandwidth)], cols)

    def _precheck_cp(self, v_min: float, v_max: float) -> None:
        """Refuse limits the instrument can't see, and refuse to start if Ewe is already outside them
        (a sign that the leads are off or reversed)."""
        cv = self.api.GetCurrentValues(self.id_, self.ch)
        lo, hi = float(cv.EweRangeMin), float(cv.EweRangeMax)
        if not hi > lo:
            lo, hi = -E_RANGE_V, E_RANGE_V
        if not (lo < v_min < v_max < hi):
            raise ValueError(f"Voltage limits {v_min:+.3f}..{v_max:+.3f} V must lie inside the measuring range "
                             f"{lo:+.2f}..{hi:+.2f} V, or a pinned reading could never trip them")
        ewe = float(cv.Ewe)
        if not v_min <= ewe <= v_max:
            raise RuntimeError(f"Ewe is {ewe:+.4f} V, already outside the limits {v_min:+.3f}..{v_max:+.3f} V; "
                               "not applying current. Check the cell leads (P1+S1 together, P2+S2+S3 together).")

    def start_cp(self, current_A: float, duration_s: float, v_min: float, v_max: float) -> None:
        if why := current_range_problem(self.i_range_name, current_A):     # last line of defence
            raise ValueError(f"CP refused: {why}")
        self.stop()
        self._precheck_cp(v_min, v_max)
        self._start("CP", "cplimit", [
            self._p("Current_step", float, float(current_A)),
            self._p("vs_initial", bool, False),
            self._p("Duration_step", float, float(duration_s)),
            self._p("Step_number", int, 0),
            self._p("Record_every_dT", float, self.record_dt_s),
            self._p("Record_every_dE", float, 1.0),
            self._p("Test1_Config", int, limit_test_config("max")),
            self._p("Test1_Value", float, float(v_max)),
            self._p("Test2_Config", int, limit_test_config("min")),
            self._p("Test2_Value", float, float(v_min)),
            self._p("Test3_Config", int, 0),
            self._p("Test3_Value", float, 0.0),
            self._p("Exit_Cond", int, 2),
            self._p("N_Cycles", int, 0),
            self._p("I_Range", int, self.i_range),
            self._p("E_Range", int, E_RANGE_2V5),
            self._p("Bandwidth", int, self.bandwidth)],
            ["t_high", "t_low", "Ewe", "I", "cycle"],
            duration=duration_s, v_min=v_min, v_max=v_max, current=current_A)

    def start_peis(self, freqs_Hz: list[float], amplitude_V: float) -> None:
        self._spectrum = []
        self._start("PEIS", "peis", [
            self._p("vs_initial", bool, True),
            self._p("vs_final", bool, True),
            self._p("Initial_Voltage_step", float, 0.0),
            self._p("Final_Voltage_step", float, 0.0),
            self._p("Duration_step", float, 0.0),
            self._p("Step_number", int, 0),
            self._p("Record_every_dT", float, self.record_dt_s),
            self._p("Record_every_dI", float, 1.0),
            self._p("Initial_frequency", float, float(max(freqs_Hz))),
            self._p("Final_frequency", float, float(min(freqs_Hz))),
            self._p("sweep", bool, False),               # False = logarithmic spacing
            self._p("Amplitude_Voltage", float, float(amplitude_V)),
            self._p("Frequency_number", int, len(freqs_Hz)),
            self._p("Average_N_times", int, 1),
            self._p("Correction", bool, False),
            self._p("Wait_for_steady", float, 0.0),
            self._p("I_Range", int, self.i_range),
            self._p("E_Range", int, E_RANGE_2V5),
            self._p("Bandwidth", int, self.bandwidth)],
            ["t_high", "t_low", "Ewe", "I"])

    def stop(self) -> None:
        if self.api is None or self.id_ is None:
            return
        self.api.StopChannel(self.id_, self.ch)
        if self._tech and not self._tech.get("ended"):
            self._tech["stopped"] = True

    def _state(self) -> int:
        return int(self.api.GetCurrentValues(self.id_, self.ch).State)

    def running(self) -> bool:
        return bool(self._tech) and not self._tech.get("ended") and self._state() != STATE_STOP

    def stop_reason(self) -> str:
        tech = self._tech
        if not tech or self.running():
            return ""
        self._pending += self._read()                    # make sure last_t includes the final points
        if tech.get("overload"):
            return "overload"
        if tech["stopped"]:
            return "stopped"
        if tech["kind"] == "CP" and tech["last_t"] < tech["duration"] - 2 * self.record_dt_s:
            return "voltage_limit"
        return "duration"

    def poll(self) -> list[PotPoint]:
        out, self._pending = self._pending + self._read(), []
        return out

    def _read(self) -> list[PotPoint]:
        tech = self._tech
        if tech is None or self.api is None:
            return []
        out: list[PotPoint] = []
        for _ in range(50):                               # GetData returns at most one buffer per call
            cv, info, record = self.api.GetData(self.id_, self.ch)
            if tech["kind"] == "CP" and not tech.get("overload") and \
                    (getattr(cv, "Saturation", 0) or getattr(cv, "Eoverflow", 0) or getattr(cv, "Ioverflow", 0)):
                self.api.StopChannel(self.id_, self.ch)      # the control loop has lost the cell
                tech["overload"] = True
            if info.NbRows == 0:
                if cv.State == STATE_STOP:
                    tech["ended"] = True
                break
            if tech["kind"] == "PEIS" and getattr(info, "ProcessIndex", 0) == 1:
                for r in decode_rows(self.api, cv, info, record, PEIS_FREQ_COLUMNS):
                    if abs(r["phase_Zwe"]) > 2 * math.pi * 1.01:   # degrees, not radians
                        r["phase_Zwe"] = math.radians(r["phase_Zwe"])
                    z = r["abs_Ewe"] / r["abs_I"] * cmath.exp(1j * r["phase_Zwe"]) if r["abs_I"] else complex(math.nan)
                    self._spectrum.append(EisPoint(r["freq"], z.real, z.imag))
                continue
            for r in decode_rows(self.api, cv, info, record, tech["columns"]):
                if tech["base"] is None:
                    tech["base"] = info.StartTime
                t_tech = r["t"] - tech["base"]
                tech["last_t"], tech["last_ewe"] = t_tech, r["Ewe"]
                out.append(PotPoint(tech["t0"] + t_tech, r["Ewe"], r.get("I", 0.0), tech["id"], tech["kind"]))
        return out

    def spectrum(self) -> list[EisPoint]:
        self._pending += self._read()
        return sorted(self._spectrum, key=lambda p: -p.freq_Hz)

    def close(self) -> None:
        if self.api is None:
            return
        try:
            self.stop()
        finally:
            try:
                self.api.Disconnect(self.id_)
            finally:
                self.api, self.id_ = None, None
