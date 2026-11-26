"""Simulated IOC execution for paper trading and backtests.

Fill model (spec):
1. A buy fills at the ask levels present ``latency_ms`` after the decision,
   never better.
2. Size is capped at displayed depth within the price cap; the rest is
   cancelled (IOC).
3. Queue competition: only ``queue_share`` of each displayed level is ours.
4. Fees per order with exact rounding.
5. Settlement comes from Kalshi's result, handled by the Engine.

``submit`` queues the order; ``poll(now_ns, books)`` executes every order whose
latency has elapsed against the book *as of now*. Replay calls ``poll`` after
applying all events up to that time, so fills see exactly the delayed book.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass

from sniper.book.orderbook import OrderBook
from sniper.clock import NS_PER_MS
from sniper.engine import OrderResult
from sniper.fees import order_fee
from sniper.strategy.sniper import OrderIntent
from sniper.units import CC_PER_CONTRACT


@dataclass
class _Pending:
    intent: OrderIntent
    client_order_id: str
    due_ns: int
    submitted_ns: int


class SimOrderManager:
    def __init__(self, latency_ms: float, queue_share: float, fee_coeff, fee_rounding, id_prefix: str = "sim") -> None:
        self.latency_ns = int(latency_ms * NS_PER_MS)
        self.queue_share = queue_share
        self.fee_coeff = fee_coeff
        self.fee_rounding = fee_rounding
        self._ids = itertools.count(1)
        self.id_prefix = id_prefix
        self.pending: list[_Pending] = []

    def submit(self, intent: OrderIntent, now_ns: int) -> str:
        coid = f"{self.id_prefix}-{next(self._ids)}"
        self.pending.append(_Pending(intent, coid, now_ns + self.latency_ns, now_ns))
        return coid

    def next_due_ns(self) -> int | None:
        return min((p.due_ns for p in self.pending), default=None)

    def poll(self, now_ns: int, books: dict[str, OrderBook]) -> list[OrderResult]:
        due = [p for p in self.pending if p.due_ns <= now_ns]
        self.pending = [p for p in self.pending if p.due_ns > now_ns]
        return [self._fill(p, books.get(p.intent.ticker)) for p in due]

    def _fill(self, p: _Pending, book: OrderBook | None) -> OrderResult:
        it = p.intent
        lat = (p.due_ns - p.submitted_ns) / NS_PER_MS
        if book is None or not book.valid:
            return OrderResult(it.ticker, p.client_order_id, "unfilled", ack_latency_ms=lat, error="no_book")
        want = it.count_cc
        available = sum(
            int(qty * self.queue_share) for price, qty in book.ask_levels(it.outcome) if price <= it.price_cap_pp
        )
        # Whole contracts only, so per-order fee rounding matches a real lot.
        got = (min(want, available) // CC_PER_CONTRACT) * CC_PER_CONTRACT
        if got <= 0:
            return OrderResult(it.ticker, p.client_order_id, "unfilled", ack_latency_ms=lat)
        remaining, cost_pp_cc = got, 0  # sweep cheapest levels first
        for price, qty in book.ask_levels(it.outcome):
            if price > it.price_cap_pp or remaining <= 0:
                break
            take = min(int(qty * self.queue_share), remaining)
            cost_pp_cc += price * take
            remaining -= take
        avg = round(cost_pp_cc / got)
        # IOC sweeping several levels is still one order: one rounded fee on the VWAP.
        fee = order_fee(got, avg, self.fee_coeff, self.fee_rounding)
        status = "filled" if got >= want else "partial"
        return OrderResult(it.ticker, p.client_order_id, status, got, avg, fee, ack_latency_ms=lat)
