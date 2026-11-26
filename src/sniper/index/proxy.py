"""1-second BRTI index sources.

Both sources emit one ``IndexPrint`` per whole UTC second. The value for second
``s`` is computed from the state as of ``s`` (everything received at or before
the boundary, nothing after). Drivers call ``advance(now_ns)`` *before* applying
an event with a later timestamp, so live and replay produce identical prints.

* ``ProxyIndex`` (spec v1): median of live venue mids, dropping venues stale
  for more than 2 s or whose mid is > 0.5% from the median.
* ``KalshiBrtiIndex``: the real BRTI value Kalshi streams on its authenticated
  ``cfbenchmarks_value`` websocket channel (see docs/spec.md, API reality check).
"""

from __future__ import annotations

import statistics
from collections import deque
from dataclasses import dataclass
from typing import Any

import orjson

from sniper.clock import NS_PER_MS, NS_PER_S
from sniper.feeds.spot.base import TopOfBook


@dataclass(frozen=True)
class IndexPrint:
    ts_sec: int
    value: float
    n_venues: int
    max_staleness_ms: float


@dataclass
class VenueHealth:
    venue: str
    live: bool
    staleness_ms: float
    mid: float | None
    outlier: bool = False


class _GridIndex:
    """Common 1 s grid emission and print history."""

    def __init__(self, history_s: int = 4 * 3600) -> None:
        self.prints: deque[IndexPrint] = deque(maxlen=history_s)
        self._next_sec: int | None = None

    def _compute(self, boundary_ns: int) -> IndexPrint | None:
        raise NotImplementedError

    def advance(self, now_ns: int) -> list[IndexPrint]:
        """Emit prints for every whole second <= now_ns not yet emitted."""
        cur = now_ns // NS_PER_S
        if self._next_sec is None:
            self._next_sec = cur
        out: list[IndexPrint] = []
        # Never backfill more than a minute after a long gap; the gap is the truth.
        if cur - self._next_sec > 60:
            self._next_sec = cur - 60
        while self._next_sec <= cur:
            p = self._compute(self._next_sec * NS_PER_S)
            if p is not None:
                self.prints.append(p)
                out.append(p)
            self._next_sec += 1
        return out

    @property
    def last(self) -> IndexPrint | None:
        return self.prints[-1] if self.prints else None

    def prints_between(self, start_sec: int, end_sec: int) -> list[IndexPrint]:
        """Prints with start_sec <= ts_sec <= end_sec."""
        return [p for p in self.prints if start_sec <= p.ts_sec <= end_sec]


class ProxyIndex(_GridIndex):
    def __init__(
        self,
        venues: tuple[str, ...] | list[str],
        max_staleness_ms: float = 2000,
        outlier_pct: float = 0.005,
        history_s: int = 4 * 3600,
    ) -> None:
        super().__init__(history_s)
        self.venues = tuple(venues)
        self.max_staleness_ms = max_staleness_ms
        self.outlier_pct = outlier_pct
        self.latest: dict[str, TopOfBook] = {}

    def on_tob(self, tob: TopOfBook) -> None:
        if tob.venue in self.venues:
            self.latest[tob.venue] = tob

    def health(self, now_ns: int) -> list[VenueHealth]:
        out = []
        for v in self.venues:
            t = self.latest.get(v)
            if t is None or t.recv_ns > now_ns:
                out.append(VenueHealth(v, False, float("inf"), None))
                continue
            st = (now_ns - t.recv_ns) / NS_PER_MS
            out.append(VenueHealth(v, st <= self.max_staleness_ms, st, t.mid))
        live = [h for h in out if h.live]
        if live:
            med = statistics.median(h.mid for h in live if h.mid is not None)
            for h in live:
                if h.mid is not None and abs(h.mid - med) / med > self.outlier_pct:
                    h.outlier = True
                    h.live = False
        return out

    def live_venues(self, now_ns: int) -> int:
        return sum(h.live for h in self.health(now_ns))

    def _compute(self, boundary_ns: int) -> IndexPrint | None:
        hs = [h for h in self.health(boundary_ns) if h.live and h.mid is not None]
        if not hs:
            return None
        return IndexPrint(
            boundary_ns // NS_PER_S,
            statistics.median(h.mid for h in hs),
            len(hs),
            max(h.staleness_ms for h in hs),
        )


def parse_brti_message(msg: dict[str, Any]) -> tuple[int, float] | None:
    """cfbenchmarks_value / _5hz message -> (source_ts_ms, value) for BRTI."""
    typ = msg.get("type")
    if typ not in ("cfbenchmarks_value", "cfbenchmarks_value_5hz"):
        return None
    body = msg.get("msg") or {}
    if body.get("index_id") != "BRTI":
        return None
    if body.get("value_usd") is not None and body.get("source_ts_ms") is not None:
        return int(body["source_ts_ms"]), float(body["value_usd"])
    data = body.get("data")
    if isinstance(data, str):
        data = orjson.loads(data)
    if not isinstance(data, dict) or "value" not in data:
        return None
    return int(data.get("time") or body.get("received_at")), float(data["value"])


class KalshiBrtiIndex(_GridIndex):
    """Real BRTI from Kalshi's feed, sampled on the same 1 s grid.

    Uses the CF source timestamp: the value for second s is the last tick with
    source time <= s. ``live_venues`` reports 7 when the feed is fresh (the real
    index aggregates all constituents) so the strategy's venue rule passes.
    """

    def __init__(self, max_staleness_ms: float = 2000, history_s: int = 4 * 3600) -> None:
        super().__init__(history_s)
        self.max_staleness_ms = max_staleness_ms
        self._ticks: deque[tuple[int, float, int]] = deque(maxlen=64)  # (src_ms, value, recv_ns)

    def on_message(self, msg: dict[str, Any], recv_ns: int) -> None:
        r = parse_brti_message(msg)
        if r is not None:
            self._ticks.append((r[0], r[1], recv_ns))

    def _latest_at(self, boundary_ns: int) -> tuple[int, float, int] | None:
        b_ms = boundary_ns // NS_PER_MS
        best = None
        for t in self._ticks:
            if t[0] <= b_ms and (best is None or t[0] >= best[0]):
                best = t
        return best

    def live_venues(self, now_ns: int) -> int:
        if not self._ticks:
            return 0
        st = (now_ns - self._ticks[-1][2]) / NS_PER_MS
        return 7 if st <= self.max_staleness_ms else 0

    def _compute(self, boundary_ns: int) -> IndexPrint | None:
        t = self._latest_at(boundary_ns)
        if t is None:
            return None
        st = boundary_ns / NS_PER_MS - t[0]
        if st > self.max_staleness_ms:
            return None
        return IndexPrint(boundary_ns // NS_PER_S, t[1], 7, st)
