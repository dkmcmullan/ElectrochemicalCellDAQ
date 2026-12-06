"""Both pumps on an NI cDAQ current-output module (e.g. NI 9265, 0-20 mA) via nidaqmx.

One task holds both channels, [A, B], for the whole session. Every write sets
both outputs at once. Channel names come from NI MAX (e.g. "cDAQ1Mod1/ao0").
"""
from __future__ import annotations


class NiCurrentPumps:
    def __init__(self, channels: tuple[str, str], stop_mA: float = 0.0, max_mA: float = 20.0):
        self.channels = channels
        self.stop_mA = stop_mA
        self.max_mA = max_mA
        self.task = None
        self.mA = (stop_mA, stop_mA)

    def _new_task(self):
        import nidaqmx                             # vendor library: imported here, never at module import
        return nidaqmx.Task("daq3-pumps")

    def connect(self) -> dict:
        self.task = self._new_task()
        for ch in self.channels:
            self.task.ao_channels.add_ao_current_chan(ch, min_val=0.0, max_val=self.max_mA / 1000)
        self.stop()
        return {"pumps": f"NI current output {', '.join(self.channels)}"}

    def set_mA(self, a_mA: float, b_mA: float) -> None:
        for v in (a_mA, b_mA):
            if not 0.0 <= v <= self.max_mA:
                raise ValueError(f"Pump current {v!r} mA is outside 0-{self.max_mA:g} mA")
        if self.task is None:
            raise RuntimeError("Pumps are not connected")
        self.task.write([a_mA / 1000, b_mA / 1000], auto_start=True)
        self.mA = (a_mA, b_mA)

    def stop(self) -> None:
        if self.task is not None:
            self.set_mA(self.stop_mA, self.stop_mA)

    def close(self) -> None:
        if self.task is None:
            return
        try:
            self.stop()
        finally:
            try:
                self.task.close()
            finally:
                self.task = None
