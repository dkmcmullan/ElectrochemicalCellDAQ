"""Agilent/Keysight 34972A scanner over VISA (pyvisa).

One READ? per scan. The channel list is configured once in connect(); every
reading comes back tagged with its channel number (FORM:READ:CHAN ON), so the
mapping never depends on scan order.

Channels:
  * main thermistors: 4-wire ohms (FRES); sense channel = channel + 10 (34901A)
  * cell voltage:     DC volts
  * extras:           whatever station.toml lists under [agilent_channels.extra]
                      (RES = 2-wire ohms, FRES = 4-wire ohms, VDC = DC volts)
"""
from __future__ import annotations

import math

OVERLOAD = 9.9e37


def _clist(channels) -> str:
    return "(@" + ",".join(str(c) for c in sorted(channels)) + ")"


class Agilent34972A:
    def __init__(self, address: str, backend: str, slot: int, thermistors: dict[str, int],
                 cell_voltage: int, extras=(), nplc: float = 1.0, timeout_s: float = 30.0):
        self.address, self.backend = address, backend
        self.nplc = nplc
        self.timeout_ms = int(timeout_s * 1000)
        self.names: dict[int, str] = {}           # channel -> output key
        self.groups: dict[str, list[int]] = {"FRES": [], "RES": [], "VOLT:DC": []}
        for name, local in thermistors.items():
            ch = slot * 100 + local
            self.names[ch] = f"R_{name}"
            self.groups["FRES"].append(ch)
        v = slot * 100 + cell_voltage
        self.names[v] = "V_cell"
        self.groups["VOLT:DC"].append(v)
        for x in extras:
            kind = {"RES": "RES", "FRES": "FRES", "VDC": "VOLT:DC"}[x.kind]
            self.names[x.channel] = ("V_" if kind == "VOLT:DC" else "R_") + x.name
            self.groups[kind].append(x.channel)
        self.inst = None

    # ---- VISA plumbing (kept tiny so tests can swap in a fake resource)
    def _open(self):
        import pyvisa                              # vendor library: imported here, never at module import
        rm = pyvisa.ResourceManager(self.backend)
        return rm.open_resource(self.address)

    def _w(self, cmd: str) -> None:
        self.inst.write(cmd)

    def _q(self, cmd: str) -> str:
        return self.inst.query(cmd).strip()

    def _check_errors(self, where: str) -> None:
        errors = []
        for _ in range(20):
            e = self._q("SYST:ERR?")
            if e.startswith("+0") or e.startswith("0,"):
                break
            errors.append(e)
        if errors:
            raise RuntimeError(f"Agilent errors after {where}: {'; '.join(errors)}")

    # ---- Scanner interface
    def connect(self) -> dict:
        self.inst = self._open()
        self.inst.timeout = self.timeout_ms
        self.inst.read_termination = "\n"
        self.inst.write_termination = "\n"
        idn = self._q("*IDN?")
        if "34972A" not in idn and "34970A" not in idn:
            raise RuntimeError(f"{self.address} is not a 34970A/34972A: {idn!r}")
        self._w("*CLS")
        self._w("*RST")
        for func, chans in self.groups.items():
            if not chans:
                continue
            self._w(f"CONF:{func} {_clist(chans)}")
            self._w(f"SENS:{func}:NPLC {self.nplc:g},{_clist(chans)}")
        self._w(f"ROUT:SCAN {_clist(self.names)}")
        self._w("FORM:READ:CHAN ON")
        self._w("FORM:READ:TIME OFF")
        self._w("FORM:READ:UNIT OFF")
        self._w("TRIG:SOUR IMM")
        self._w("TRIG:COUN 1")
        self._check_errors("configuring the scan")
        return {"scanner": idn, "scan_list": _clist(self.names), "nplc": self.nplc}

    def read(self) -> dict[str, float]:
        raw = self._q("READ?")
        vals = [float(x) for x in raw.split(",") if x.strip()]
        if len(vals) != 2 * len(self.names):
            raise RuntimeError(f"Agilent READ? returned {len(vals)} numbers, expected {2 * len(self.names)}: "
                               f"{raw[:200]!r}")
        out: dict[str, float] = {}
        for value, ch in zip(vals[0::2], vals[1::2]):
            key = self.names.get(int(round(ch)))
            if key is None:
                raise RuntimeError(f"Agilent returned unexpected channel {ch:g}")
            out[key] = math.inf if abs(value) >= OVERLOAD else value
        missing = [k for k in self.names.values() if k not in out]
        if missing:
            raise RuntimeError(f"Agilent scan is missing {missing}")
        return out

    def close(self) -> None:
        if self.inst is not None:
            try:
                self.inst.close()
            finally:
                self.inst = None
