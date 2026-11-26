"""Live order manager: one IOC limit order per approved intent, never resent.

Safety protocol (Kalshi: a ``client_order_id`` does not dedupe an order that has
already closed, and an IOC closes immediately):

1. Write the intent + client_order_id to the ledger *before* sending.
2. Send once. Never retry a create.
3. If the response is lost or times out, look the order up by client_order_id
   (after ``order_timeout_s``, a few attempts). If it still cannot be found the
   result is ``unknown``: the window is treated as possibly positioned, the
   guard latches a kill, and settlement reconciliation against
   /portfolio/positions decides the truth.
4. Compare each reported fee to the formula; alert on mismatch.
5. A local rate limiter caps orders per window (defence in depth with the guard).
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Callable
from decimal import Decimal

from sniper.clients.kalshi_rest import KalshiAPIError, KalshiRest, OrderRequest
from sniper.config import Config
from sniper.engine import OrderResult
from sniper.fees import fee_mismatch
from sniper.strategy.sniper import OrderIntent
from sniper.units import CC_PER_CONTRACT, PP_PER_DOLLAR, parse_count, parse_price

log = logging.getLogger(__name__)


class LiveOrderManager:
    def __init__(
        self,
        cfg: Config,
        rest: KalshiRest,
        on_write_ahead: Callable[[str, OrderIntent], None],
        on_alert: Callable[[str], None],
    ) -> None:
        self.cfg = cfg
        self.rest = rest
        self.on_write_ahead = on_write_ahead
        self.on_alert = on_alert
        self.sent_per_window: dict[str, int] = {}
        self.ack_ms: list[float] = []

    @staticmethod
    def new_client_order_id(ticker: str) -> str:
        return f"snp-{uuid.uuid4().hex[:24]}"

    def to_request(self, intent: OrderIntent, coid: str) -> OrderRequest:
        return OrderRequest(
            ticker=intent.ticker,
            outcome=intent.outcome,
            count_cc=intent.count_cc,
            price_pp=intent.price_cap_pp,
            client_order_id=coid,
            time_in_force="immediate_or_cancel",
            self_trade_prevention_type=self.cfg.exec.self_trade_prevention,
        )

    async def execute(self, intent: OrderIntent) -> OrderResult:
        n = self.sent_per_window.get(intent.ticker, 0)
        if n >= self.cfg.risk.max_orders_per_window:
            return OrderResult(intent.ticker, "", "rejected", error="local_rate_limit")
        self.sent_per_window[intent.ticker] = n + 1
        coid = self.new_client_order_id(intent.ticker)
        self.on_write_ahead(coid, intent)
        req = self.to_request(intent, coid)
        t0 = time.perf_counter()
        try:
            resp = await asyncio.wait_for(self.rest.create_order(req), timeout=self.cfg.exec.order_timeout_s)
        except KalshiAPIError as e:
            if e.status == 409 and e.code == "order_already_exists":
                return await self._lookup(intent, coid, "duplicate_client_id")
            log.error("order rejected: %s", e)
            return OrderResult(intent.ticker, coid, "rejected", error=f"{e.status}:{e.code}")
        except (TimeoutError, OSError, Exception) as e:  # noqa: BLE001 - outcome unknown: never resend
            log.error("order send outcome unknown (%s); looking up %s", type(e).__name__, coid)
            return await self._lookup(intent, coid, type(e).__name__)
        ack = (time.perf_counter() - t0) * 1000
        self.ack_ms.append(ack)
        return self._from_create(intent, coid, resp, ack)

    def _from_create(self, intent: OrderIntent, coid: str, resp: dict, ack_ms: float) -> OrderResult:
        filled = parse_count(resp.get("fill_count", "0"))
        if filled <= 0:
            return OrderResult(intent.ticker, coid, "unfilled", ack_latency_ms=ack_ms)
        yes_avg = parse_price(resp["average_fill_price"])
        avg = yes_avg if intent.outcome == "yes" else PP_PER_DOLLAR - yes_avg
        fee_per = Decimal(resp.get("average_fee_paid") or "0")
        fee = fee_per * Decimal(filled) / CC_PER_CONTRACT
        self._check_fee(fee, filled, avg)
        status = "filled" if filled >= intent.count_cc else "partial"
        return OrderResult(intent.ticker, coid, status, filled, avg, fee, True, ack_ms)

    def _check_fee(self, fee: Decimal, filled_cc: int, avg_pp: int) -> None:
        if fee_mismatch(fee, filled_cc, avg_pp, self.cfg.fees.taker_coeff, self.cfg.fees.rounding_usd + Decimal("0.01")):
            self.on_alert(f"FEE MISMATCH: reported {fee} for {filled_cc / 100} @ {avg_pp / 100}c")

    async def _lookup(self, intent: OrderIntent, coid: str, why: str) -> OrderResult:
        for _ in range(3):
            await asyncio.sleep(self.cfg.exec.order_timeout_s)
            try:
                o = await self.rest.find_order_by_client_id(intent.ticker, coid)
            except Exception as e:  # noqa: BLE001
                log.warning("order lookup failed: %s", e)
                continue
            if o is None:
                continue
            filled = parse_count(o.get("fill_count_fp", "0"))
            if filled <= 0:
                return OrderResult(intent.ticker, coid, "unfilled", error=why)
            cost = Decimal(o.get("taker_fill_cost_dollars") or "0") + Decimal(o.get("maker_fill_cost_dollars") or "0")
            avg = int(cost / (Decimal(filled) / CC_PER_CONTRACT) * PP_PER_DOLLAR) if filled else 0
            fee = Decimal(o.get("taker_fees_dollars") or "0") + Decimal(o.get("maker_fees_dollars") or "0")
            st = "filled" if filled >= intent.count_cc else "partial"
            return OrderResult(intent.ticker, coid, st, filled, avg, fee, True, error=why)
        self.on_alert(f"ORDER OUTCOME UNKNOWN for {intent.ticker} ({coid}); trading killed until reconciled")
        return OrderResult(intent.ticker, coid, "unknown", error=why)

    def new_window(self, ticker: str) -> None:
        self.sent_per_window.pop(ticker, None)

    async def cancel_all(self) -> None:
        try:
            await self.rest.cancel_all_orders()
        except Exception as e:  # noqa: BLE001
            self.on_alert(f"cancel_all failed: {e}")
