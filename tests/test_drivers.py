"""Stage 4: real drivers, tested against stand-ins for the vendor libraries (no hardware here)."""
import math
import re
import queue
import threading
import time
from types import SimpleNamespace

import pytest

from daq3.core.clock import FakeClock
from daq3.core.config import ConfigError, ExtraChannel, load_station, parse_station
from daq3.drivers.agilent_34972a import Agilent34972A
from daq3.drivers.biologic_vsp300 import VSP300, limit_test_config
from daq3.drivers.ni_pumps import NiCurrentPumps
from daq3.drivers.null import NoPotentiostat
from daq3.engine.context import EndManual, ManualAction
from daq3.engine.engine import execute_manual, execute_run, make_instruments
from daq3.store import reader

EXTRAS = """
[agilent_channels.extra]
jacketA_in  = { channel = 301, kind = "RES" }
jacketA_out = { channel = 302, kind = "RES" }
"""


def with_extras(station_path, tmp_path, extra=EXTRAS, replace=("", "")):
    # drop whatever extra channels the real station.toml lists, then add the test's own
    text = re.sub(r"\[agilent_channels\.extra\][^\[]*", "", station_path.read_text()).replace(*replace)
    text = text.replace("[calibration]", extra + "\n[calibration]")
    p = tmp_path / "station.toml"
    p.write_text(text.replace('"calibration/', f'"{station_path.parent.as_posix()}/calibration/'))
    return p


# --------------------------------------------------------------------------- config

def test_extras_parse_and_reject_clashes(station_path, tmp_path):
    cfg = load_station(with_extras(station_path, tmp_path))
    assert cfg.agilent.extra == (ExtraChannel("jacketA_in", 301, "RES"), ExtraChannel("jacketA_out", 302, "RES"))
    real = load_station(station_path).agilent.extra       # the bench's own extras (if any) must parse too
    assert all(x.kind in ("RES", "FRES", "VDC") for x in real)
    text = with_extras(station_path, tmp_path, EXTRAS.replace("301", "203")).read_text()
    with pytest.raises(ConfigError, match="already in use"):
        parse_station(text)
    text = with_extras(station_path, tmp_path, EXTRAS.replace('"RES"', '"OHMS"', 1)).read_text()
    with pytest.raises(ConfigError, match="kind"):
        parse_station(text)


# --------------------------------------------------------------------------- Agilent

class FakeVisa:
    def __init__(self, readings):
        self.writes, self.readings = [], readings
        self.timeout = None

    def write(self, cmd):
        self.writes.append(cmd)

    def query(self, cmd):
        if cmd == "*IDN?":
            return "Agilent Technologies,34972A,MY49003738,1.17-1.12-02-02\n"
        if cmd == "SYST:ERR?":
            return '+0,"No error"\n'
        if cmd == "READ?":
            return ",".join(f"{v:+.9E},{ch}" for ch, v in self.readings) + "\n"
        raise AssertionError(cmd)

    def close(self):
        pass


def test_agilent_configures_once_and_maps_by_channel():
    extras = (ExtraChannel("jacketA_in", 301, "RES"),)
    readings = [(201, 10012.5), (202, 9.9e37), (208, -0.0543), (301, 11000.0)]
    ag = Agilent34972A("ADDR", "@sim", 2, {"sideA_inlet": 1, "sideA_outlet": 2}, 8, extras, nplc=2)
    ag._open = lambda: FakeVisa(readings)
    info = ag.connect()
    w = ag.inst.writes
    assert "CONF:FRES (@201,202)" in w and "CONF:VOLT:DC (@208)" in w and "CONF:RES (@301)" in w
    assert "SENS:FRES:NPLC 2,(@201,202)" in w
    assert "ROUT:SCAN (@201,202,208,301)" in w and "FORM:READ:CHAN ON" in w
    assert info["scan_list"] == "(@201,202,208,301)"
    out = ag.read()
    assert out == {"R_sideA_inlet": 10012.5, "R_sideA_outlet": math.inf, "V_cell": -0.0543,
                   "R_jacketA_in": 11000.0}


def test_agilent_refuses_a_short_scan():
    ag = Agilent34972A("ADDR", "@sim", 2, {"sideA_inlet": 1}, 8)
    ag._open = lambda: FakeVisa([(201, 10000.0)])
    ag.connect()
    with pytest.raises(RuntimeError, match="expected 4"):
        ag.read()


# --------------------------------------------------------------------------- pumps

class FakeTask:
    def __init__(self):
        self.chans, self.writes, self.closed = [], [], False
        self.ao_channels = SimpleNamespace(add_ao_current_chan=lambda ch, min_val, max_val:
                                           self.chans.append((ch, min_val, max_val)))

    def write(self, data, auto_start):
        self.writes.append(list(data))

    def close(self):
        self.closed = True


def test_pumps_write_amps_and_stop_on_close():
    p = NiCurrentPumps(("cDAQ1Mod1/ao0", "cDAQ1Mod1/ao1"), stop_mA=0.0, max_mA=20.0)
    task = FakeTask()
    p._new_task = lambda: task
    p.connect()
    assert task.chans == [("cDAQ1Mod1/ao0", 0.0, 0.02), ("cDAQ1Mod1/ao1", 0.0, 0.02)]
    p.set_mA(8.0, 12.5)
    assert task.writes[-1] == pytest.approx([0.008, 0.0125])
    with pytest.raises(ValueError):
        p.set_mA(25.0, 4.0)
    p.close()
    assert task.writes[-1] == [0.0, 0.0] and task.closed


# --------------------------------------------------------------------------- VSP-300

class FakeKbio:
    """Just enough of BioLogic's kbio API: one channel, data handed out in GetData-sized blocks."""
    TB = 1e-3

    def __init__(self):
        self.state, self.blocks, self.loaded = 0, [], []
        self.ewe, self.flags = 0.0, {}

    def StopChannel(self, id_, ch):
        self.state = 0

    def LoadTechnique(self, id_, ch, file, parms, first, last, display):
        self.loaded.append((file, parms))

    def StartChannel(self, id_, ch):
        self.state = 1

    def GetCurrentValues(self, id_, ch):
        return SimpleNamespace(State=self.state, Ewe=self.ewe, EweRangeMin=-2.5, EweRangeMax=2.5)

    def GetData(self, id_, ch):
        cv = SimpleNamespace(State=self.state, TimeBase=self.TB, **self.flags)
        if not self.blocks:
            return cv, SimpleNamespace(NbRows=0, NbCols=0, StartTime=0.0, ProcessIndex=0), []
        info, rec = self.blocks.pop(0)
        return cv, info, rec

    def ConvertNumericIntoSingle(self, v):
        return float(v)

    # test helpers
    def cp_block(self, rows, start=0.0):
        rec = []
        for t, e, i in rows:
            ticks = int(round(t / self.TB))
            rec += [ticks >> 32, ticks & 0xFFFFFFFF, e, i, 0]
        self.blocks.append((SimpleNamespace(NbRows=len(rows), NbCols=5, StartTime=start, ProcessIndex=0), rec))


def make_vsp(clock):
    v = VSP300("USB0", 1, "/nowhere", clock, i_range="1A")
    v.api, v.id_, v.suffix = FakeKbio(), 0, "4"
    v._file = lambda name: name
    v._p = lambda name, typ, value, index=0: (name, value)
    v._make_parms = lambda api, *p: dict(p)
    return v


def test_vsp_cp_points_land_on_the_engine_clock_with_limits_in_hardware():
    clock = FakeClock(0)
    clock.advance(100.0)
    v = make_vsp(clock)
    v.start_cp(0.5, 60.0, -0.3, 0.3)
    file, parms = v.api.loaded[-1]
    assert file == "cplimit4.ecc" and parms["I_Range"] == 10 and parms["Duration_step"] == 60.0
    assert parms["Bandwidth"] == 5
    assert (parms["Test1_Config"], parms["Test1_Value"]) == (limit_test_config("max"), 0.3)
    assert (parms["Test2_Config"], parms["Test2_Value"]) == (limit_test_config("min"), -0.3)
    v.api.cp_block([(0.0, 0.01, 0.5), (1.0, 0.02, 0.5)], start=5.0)
    pts = v.poll()
    assert [p.t_s for p in pts] == pytest.approx([100.0, 101.0])
    assert pts[1].ewe_V == 0.02 and pts[1].i_A == 0.5 and pts[1].technique == "CP"
    assert v.running()
    # the instrument ends the step early on its voltage limit
    v.api.cp_block([(2.0, 0.31, 0.5)], start=5.0)
    v.api.state = 0
    assert not v.running()
    assert v.stop_reason() == "voltage_limit"
    assert [p.ewe_V for p in v.poll()] == [0.31]       # the point read by stop_reason is not lost


def test_vsp_stop_reasons():
    v = make_vsp(FakeClock(0))
    v.start_cp(0.5, 3.0, -0.3, 0.3)
    v.api.cp_block([(0.0, 0.01, 0.5), (3.0, 0.02, 0.5)])
    v.api.state = 0
    assert v.stop_reason() == "duration"
    v.start_cp(0.5, 60.0, -0.3, 0.3)
    v.stop()
    assert v.stop_reason() == "stopped"


def test_vsp_peis_spectrum():
    v = make_vsp(FakeClock(0))
    v.start_peis([1e4, 1e3, 100.0], 0.01)
    parms = v.api.loaded[-1][1]
    assert parms["Initial_frequency"] == 1e4 and parms["Final_frequency"] == 100.0
    assert parms["Frequency_number"] == 3 and parms["sweep"] is False
    rec = []
    for f, z, ph in ((1e4, 0.05, 0.0), (1e3, 0.08, -0.5), (100.0, 0.1, -0.2)):
        rec += [f, z * 0.01, 0.01, ph, 0, 0, 0]
    v.api.blocks.append((SimpleNamespace(NbRows=3, NbCols=7, StartTime=0.0, ProcessIndex=1), rec))
    spec = v.spectrum()
    assert [p.freq_Hz for p in spec] == [1e4, 1e3, 100.0]
    assert spec[1].re_ohm == pytest.approx(0.08 * math.cos(-0.5))
    assert spec[1].im_ohm == pytest.approx(0.08 * math.sin(-0.5))


def test_real_instruments_build_without_vendor_libraries(station_path):
    cfg = load_station(station_path)
    pot, scanner, pumps, _ = make_instruments(cfg, {}, {}, FakeClock(0), fake=False)
    assert isinstance(pot, VSP300) and isinstance(scanner, Agilent34972A) and isinstance(pumps, NiCurrentPumps)


# --------------------------------------------------------------------------- engine with extras / no potentiostat

def test_extra_channels_are_logged_and_exported(station_path, tmp_path, tiny_recipe):
    st = with_extras(station_path, tmp_path)
    folder, outcome = execute_run(st, tiny_recipe, tmp_path / "runs", fake=True, speed=0)
    assert outcome == "COMPLETE"
    con = reader.open_ro(folder)
    rows = reader.aux_since(con)
    assert len(rows) > 10 and set(rows[-1]) == {"t_run_s", "R_jacketA_in_ohm", "R_jacketA_out_ohm"}
    assert any(e["kind"] == "extra_uncalibrated" for e in reader.events_since(con))
    header = (folder / "aux.csv").read_text().splitlines()[0]
    assert header == "t_run_s,R_jacketA_in_ohm,R_jacketA_out_ohm"


def test_manual_session_without_a_potentiostat_refuses_current(station_path, quick_recipe, tmp_path):
    from daq3.core.pumps import load_pump_calibration
    from daq3.core.thermistor import load_thermistor_calibration
    from daq3.drivers.fake import FakeBench, FakePumps, FakeScanner
    cfg = load_station(station_path)
    clock = FakeClock(2000)
    therm, _ = load_thermistor_calibration(cfg.thermistor_calibration, cfg.agilent.slot, cfg.agilent.thermistors)
    curves, _ = load_pump_calibration(cfg.pump_calibration)
    bench = FakeBench(clock, therm, curves)
    instruments = (NoPotentiostat(), FakeScanner(bench), FakePumps(bench), None)
    commands, out = queue.Queue(), {}
    th = threading.Thread(target=lambda: out.setdefault("r", execute_manual(
        station_path, None, tmp_path / "runs", fake=True, clock=clock, commands=commands,
        recipe_text=quick_recipe.read_text(), instruments=instruments)))
    th.start()
    time.sleep(0.3)
    for a in (ManualAction("set_flow", {"A_ml_min": 8, "B_ml_min": 8}),
              ManualAction("apply_current", {"current_A": 0.5, "duration_s": 60}), EndManual()):
        commands.put(a)
        time.sleep(0.3)
    th.join(timeout=60)
    folder, outcome = out["r"]
    assert outcome == "COMPLETE"
    con = reader.open_ro(folder)
    assert [s["kind"] for s in reader.steps(con)] == ["set_flow"]
    refused = [e for e in reader.events_since(con) if e["kind"] == "manual_refused"]
    assert refused and "no potentiostat" in refused[0]["message"]


def test_vsp_refuses_current_when_leads_look_wrong():
    v = make_vsp(FakeClock(0))
    with pytest.raises(ValueError, match="measuring range"):
        v.start_cp(0.01, 20.0, -2.6, 0.3)             # a pinned -2.5 V reading could never trip -2.6 V
    v.api.ewe = -1.587                                # reversed sense leads on a battery
    with pytest.raises(RuntimeError, match="already outside"):
        v.start_cp(0.01, 20.0, -0.3, 0.3)
    assert v.api.loaded == []                         # nothing was ever loaded or started


def test_vsp_stops_on_overload():
    v = make_vsp(FakeClock(0))
    v.start_cp(0.01, 20.0, -0.3, 0.3)
    v.api.flags = {"Saturation": 1}
    v.api.cp_block([(0.0, 0.01, 5.25)])
    v.poll()
    assert v.api.state == 0 and v.stop_reason() == "overload"


def test_cp_verdict_flags_the_bench_failures():
    from daq3.apps.cli import cp_verdict
    from daq3.core.measurements import PotPoint
    good = [PotPoint(t, 1.5866 + 1e-4 * t, 0.0100, 1, "CP") for t in range(20)]
    assert all(l.startswith("PASS") for l in cp_verdict(good, 0.01, 1.5866, "duration"))
    runaway = [PotPoint(t, -2.5008, 0.051, 1, "CP") for t in range(20)]
    lines = cp_verdict(runaway, 0.01, -1.587, "duration")
    assert sum(l.startswith("FAIL") for l in lines) >= 3
