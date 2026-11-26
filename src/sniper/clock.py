"""Injectable clock. Strategy, model and risk code read time only through a Clock.

Live code uses WallClock; replay and tests use SimClock, which the driver advances.
"""

from __future__ import annotations

import time
from typing import Protocol

NS_PER_S = 1_000_000_000
NS_PER_MS = 1_000_000


class Clock(Protocol):
    def now_ns(self) -> int: ...


class WallClock:
    """Real time (UTC epoch nanoseconds). The only wall-clock read in the codebase."""

    def now_ns(self) -> int:
        return time.time_ns()


class SimClock:
    """Manually driven clock for replay and tests. Time may never go backwards."""

    def __init__(self, start_ns: int = 0) -> None:
        self._now = start_ns

    def now_ns(self) -> int:
        return self._now

    def set(self, t_ns: int) -> None:
        if t_ns < self._now:
            raise ValueError(f"SimClock cannot go backwards: {t_ns} < {self._now}")
        self._now = t_ns

    def advance(self, dt_ns: int) -> None:
        self.set(self._now + dt_ns)


def now_s(clock: Clock) -> float:
    return clock.now_ns() / NS_PER_S
