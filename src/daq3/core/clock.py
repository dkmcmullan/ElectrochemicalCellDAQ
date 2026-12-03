"""Clocks. The engine never calls time.* directly, so fake runs can go 100x faster.

wait_for() is how the engine sleeps between scans: it returns early, with the
command, the moment the GUI sends one (e.g. ABORT).
"""
from __future__ import annotations

import queue
import time
from typing import Any


class RealClock:
    def now(self) -> float:
        return time.monotonic()

    def unix(self) -> float:
        return time.time()

    def wait_for(self, q: queue.Queue, seconds: float) -> Any | None:
        try:
            return q.get(timeout=max(0.0, seconds)) if seconds > 0 else q.get_nowait()
        except queue.Empty:
            return None


class FakeClock:
    """Virtual time. speed = simulated seconds per real second; 0 = no real waiting at all."""

    def __init__(self, speed: float = 100.0, start_unix: float | None = None):
        self.speed = speed
        self._t = 0.0
        self._start_unix = time.time() if start_unix is None else start_unix

    def now(self) -> float:
        return self._t

    def unix(self) -> float:
        return self._start_unix + self._t

    def advance(self, seconds: float) -> None:
        self._t += max(0.0, seconds)

    def wait_for(self, q: queue.Queue, seconds: float) -> Any | None:
        seconds = max(0.0, seconds)
        if self.speed <= 0:
            try:
                cmd = q.get_nowait()
                return cmd
            except queue.Empty:
                self.advance(seconds)
                return None
        real_start = time.monotonic()
        try:
            cmd = q.get(timeout=seconds / self.speed) if seconds > 0 else q.get_nowait()
        except queue.Empty:
            self.advance(seconds)
            return None
        self.advance(min(seconds, (time.monotonic() - real_start) * self.speed))
        return cmd
