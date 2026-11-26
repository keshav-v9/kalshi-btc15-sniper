"""Kalshi order book for one market: YES and NO bid ladders, derived asks.

Kalshi lists bids only. YES ask = 1 - best NO bid; NO ask = 1 - best YES bid.
Ladders are stored in each outcome's own price terms (pp) with counts in cc.

Sequencing: websocket messages carry a per-subscription ``seq``. The WS client
detects gaps and calls ``invalidate()``; the book then refuses to quote
(``valid`` is False) until a fresh snapshot is applied. Trading is blocked by
the strategy whenever the book is invalid or stale.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sniper.units import PP_PER_DOLLAR


@dataclass
class OrderBook:
    ticker: str
    yes_bids: dict[int, int] = field(default_factory=dict)  # yes price pp -> cc
    no_bids: dict[int, int] = field(default_factory=dict)  # no price pp -> cc
    valid: bool = False
    last_update_ns: int = 0

    # ---- mutation ----------------------------------------------------------------
    def apply_snapshot(self, yes: list[tuple[int, int]], no: list[tuple[int, int]], ts_ns: int) -> None:
        self.yes_bids = {p: q for p, q in yes if q > 0}
        self.no_bids = {p: q for p, q in no if q > 0}
        self.valid = True
        self.last_update_ns = ts_ns

    def apply_delta(self, side: str, price_pp: int, delta_cc: int, ts_ns: int) -> None:
        if not self.valid:
            return  # drop deltas until a snapshot rebuilds the book
        ladder = self.yes_bids if side == "yes" else self.no_bids
        new = ladder.get(price_pp, 0) + delta_cc
        if new < 0:
            # A negative level means we missed something: force a resnapshot.
            self.invalidate()
            return
        if new == 0:
            ladder.pop(price_pp, None)
        else:
            ladder[price_pp] = new
        self.last_update_ns = ts_ns

    def invalidate(self) -> None:
        self.valid = False

    # ---- queries -----------------------------------------------------------------
    def best_bid(self, outcome: str) -> tuple[int, int] | None:
        ladder = self.yes_bids if outcome == "yes" else self.no_bids
        if not ladder:
            return None
        p = max(ladder)
        return p, ladder[p]

    def best_ask(self, outcome: str) -> tuple[int, int] | None:
        """Best ask for buying ``outcome`` = 1 - best bid of the opposite outcome."""
        opp = self.best_bid("no" if outcome == "yes" else "yes")
        if opp is None:
            return None
        return PP_PER_DOLLAR - opp[0], opp[1]

    def ask_levels(self, outcome: str) -> list[tuple[int, int]]:
        """All ask levels for ``outcome``, cheapest first, as (price pp, cc)."""
        opp = self.no_bids if outcome == "yes" else self.yes_bids
        return sorted(((PP_PER_DOLLAR - p, q) for p, q in opp.items()), key=lambda x: x[0])

    def depth_up_to(self, outcome: str, cap_pp: int) -> int:
        """Contracts (cc) buyable for ``outcome`` at prices <= cap_pp."""
        return sum(q for p, q in self.ask_levels(outcome) if p <= cap_pp)

    def spread(self, outcome: str) -> int | None:
        """ask - bid for ``outcome`` in pp (equals the other outcome's spread)."""
        a, b = self.best_ask(outcome), self.best_bid(outcome)
        if a is None or b is None:
            return None
        return a[0] - b[0]

    def mid(self) -> float | None:
        """YES mid in dollars."""
        a, b = self.best_ask("yes"), self.best_bid("yes")
        if a is None or b is None:
            return None
        return (a[0] + b[0]) / 2 / PP_PER_DOLLAR

    def is_crossed(self) -> bool:
        a, b = self.best_ask("yes"), self.best_bid("yes")
        return a is not None and b is not None and b[0] >= a[0]

    def stale(self, now_ns: int, max_age_ms: float) -> bool:
        return (now_ns - self.last_update_ns) > max_age_ms * 1_000_000
