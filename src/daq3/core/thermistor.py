"""Thermistor calibration: the v2 file and convention, unchanged.

Model (per channel):  1/T[K] = c0 + c1*ln(R) + c2*ln(R)^3

The v2 calibration CSV is used byte-for-byte, so its SHA-256 matches the hash
recorded in v2 runs. Thermocouple rows in that file are ignored.
"""
from __future__ import annotations

import csv
import hashlib
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping


@dataclass(frozen=True)
class ThermistorCal:
    name: str
    channel: int            # e.g. 201
    sense_channel: int      # e.g. 211 (4-wire)
    c0: float
    c1: float
    c2: float
    rms_error_C: float
    max_abs_error_C: float
    reference_min_C: float
    reference_max_C: float


def steinhart_hart(cal: ThermistorCal, ohms: float) -> float:
    """Resistance [ohm] -> temperature [degC]. NaN for invalid input."""
    if not math.isfinite(ohms) or ohms <= 0 or ohms >= 1e30:
        return math.nan
    lr = math.log(ohms)
    inv = cal.c0 + cal.c1 * lr + cal.c2 * lr ** 3
    return 1.0 / inv - 273.15 if inv > 0 else math.nan


def resistance_for_temperature(cal: ThermistorCal, temp_C: float) -> float:
    """Inverse of steinhart_hart by bisection. Used by the fake instruments."""
    lo, hi = 1.0, 1e8
    for _ in range(100):
        mid = math.sqrt(lo * hi)         # bisect in log space
        if steinhart_hart(cal, mid) > temp_C:
            lo = mid                     # NTC: higher resistance = colder
        else:
            hi = mid
    return math.sqrt(lo * hi)


def load_thermistor_calibration(path: Path, slot: int,
                                names_to_local: Mapping[str, int]) -> tuple[dict[str, ThermistorCal], str]:
    """Return {name: ThermistorCal} for the configured thermistors, and the file's SHA-256."""
    raw = Path(path).read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    rows = list(csv.DictReader(raw.decode("utf-8-sig").splitlines()))
    by_channel: dict[int, dict] = {}
    for row in rows:
        ch = int(row["measurement_channel"])
        if ch in by_channel:
            raise ValueError(f"{path.name}: duplicate calibration for channel {ch}")
        by_channel[ch] = row

    cals = {}
    for name, local in names_to_local.items():
        ch = slot * 100 + local
        row = by_channel.get(ch)
        if row is None:
            raise ValueError(f"{path.name}: no calibration for {name} (channel {ch})")
        if row["model"].strip().lower() != "steinhart_hart":
            raise ValueError(f"{path.name}: channel {ch} ({name}) is not a Steinhart-Hart thermistor row")
        sense = int(row["sense_channel"])
        if sense != ch + 10:
            raise ValueError(f"{path.name}: channel {ch} sense is {sense}, expected {ch + 10} (4-wire)")
        cal = ThermistorCal(
            name=name, channel=ch, sense_channel=sense,
            c0=float(row["coefficient_0"]), c1=float(row["coefficient_1"]), c2=float(row["coefficient_2"]),
            rms_error_C=float(row["rms_error_C"]), max_abs_error_C=float(row["max_abs_error_C"]),
            reference_min_C=float(row["reference_min_C"]), reference_max_C=float(row["reference_max_C"]),
        )
        if not all(math.isfinite(x) for x in (cal.c0, cal.c1, cal.c2)):
            raise ValueError(f"{path.name}: non-finite coefficients on channel {ch}")
        cals[name] = cal
    return cals, sha


def load_extra_calibrations(path: Path, extras) -> tuple[dict[str, ThermistorCal], list[str]]:
    """Calibrations for logged-only extra channels, matched by measurement_channel.

    Unlike the main thermistors, a missing row is not an error: that channel is
    logged as resistance only, and can be converted later once it is calibrated.
    Returns ({name: cal}, [names without a calibration]).
    """
    rows = list(csv.DictReader(Path(path).read_bytes().decode("utf-8-sig").splitlines()))
    by_channel = {int(r["measurement_channel"]): r for r in rows}
    cals, missing = {}, []
    for x in extras:
        if x.kind == "VDC":
            continue
        row = by_channel.get(x.channel)
        if row is None or row["model"].strip().lower() != "steinhart_hart":
            missing.append(x.name)
            continue
        sense = row.get("sense_channel") or x.channel
        cals[x.name] = ThermistorCal(
            name=x.name, channel=x.channel, sense_channel=int(float(sense)),
            c0=float(row["coefficient_0"]), c1=float(row["coefficient_1"]), c2=float(row["coefficient_2"]),
            rms_error_C=float(row["rms_error_C"]), max_abs_error_C=float(row["max_abs_error_C"]),
            reference_min_C=float(row["reference_min_C"]), reference_max_C=float(row["reference_max_C"]),
        )
    return cals, missing
