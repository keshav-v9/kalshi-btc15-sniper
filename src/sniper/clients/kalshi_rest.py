"""Async Kalshi Trade API v2 REST client.

API reality (verified against docs.kalshi.com/openapi.yaml, Nov 2026):
* Order writes use ``POST /portfolio/events/orders`` (V2). The legacy
  ``/portfolio/orders`` write endpoints return 410 Gone.
* V2 orders are quoted from the YES leg: ``side=bid`` buys YES at ``price``;
  ``side=ask`` sells YES, which is buying NO at ``1 - price``.
* Prices and counts are fixed-point strings (see sniper.units).
* ``client_order_id`` does NOT dedupe an order that has already closed (an IOC
  closes immediately). Never blindly resend; look the order up instead.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx
import orjson

from sniper.clients.auth import Signer
from sniper.units import fmt_count, fmt_price


class KalshiAPIError(Exception):
    def __init__(self, status: int, code: str, message: str, path: str) -> None:
        super().__init__(f"{status} {code} {message} ({path})")
        self.status = status
        self.code = code
        self.message = message
        self.path = path


class TokenBucket:
    """Client-side rate limit kept under the account tier. Uses monotonic time (I/O layer)."""

    def __init__(self, rate_per_s: float, capacity: float | None = None) -> None:
        self.rate = rate_per_s
        self.capacity = capacity or rate_per_s
        self._tokens = self.capacity
        self._last = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self, cost: float = 1.0) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                self._tokens = min(self.capacity, self._tokens + (now - self._last) * self.rate)
                self._last = now
                if self._tokens >= cost:
                    self._tokens -= cost
                    return
                await asyncio.sleep((cost - self._tokens) / self.rate)


@dataclass(frozen=True)
class OrderRequest:
    """A buy of one outcome, expressed in outcome terms; converted to V2 YES-leg on send."""

    ticker: str
    outcome: str  # "yes" | "no"
    count_cc: int
    price_pp: int  # limit price of the outcome being bought
    client_order_id: str
    time_in_force: str = "immediate_or_cancel"
    self_trade_prevention_type: str = "taker_at_cross"
    action: str = "buy"  # "buy" | "sell" (sell = reduce existing outcome position)

    def to_v2_body(self) -> dict[str, Any]:
        if self.outcome not in ("yes", "no"):
            raise ValueError(self.outcome)
        if not 0 < self.price_pp < 10_000:
            raise ValueError(f"price {self.price_pp} out of range")
        buy_yes = (self.outcome == "yes") == (self.action == "buy")
        side = "bid" if buy_yes else "ask"
        yes_price = self.price_pp if self.outcome == "yes" else 10_000 - self.price_pp
        body: dict[str, Any] = {
            "ticker": self.ticker,
            "client_order_id": self.client_order_id,
            "side": side,
            "count": fmt_count(self.count_cc),
            "price": fmt_price(yes_price),
            "time_in_force": self.time_in_force,
            "self_trade_prevention_type": self.self_trade_prevention_type,
            "cancel_order_on_pause": True,
        }
        if self.action == "sell":
            body["reduce_only"] = True
        return body


class KalshiRest:
    def __init__(
        self,
        base_url: str,
        signer: Signer | None = None,
        rate_per_s: float = 8.0,
        timeout_s: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
        on_latency: Callable[[str, float], None] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._path_prefix = urlparse(self.base_url).path  # e.g. /trade-api/v2
        self.signer = signer
        self.bucket = TokenBucket(rate_per_s)
        self._client = httpx.AsyncClient(timeout=timeout_s, transport=transport)
        self._on_latency = on_latency

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        auth: bool = True,
    ) -> Any:
        await self.bucket.acquire()
        headers = {"Content-Type": "application/json"}
        if auth:
            if self.signer is None:
                raise RuntimeError(f"{method} {path} needs credentials")
            headers.update(self.signer.headers(method, self._path_prefix + path))
        t0 = time.perf_counter()
        resp = await self._client.request(
            method,
            self.base_url + path,
            params={k: v for k, v in (params or {}).items() if v is not None},
            content=orjson.dumps(body) if body is not None else None,
            headers=headers,
        )
        if self._on_latency:
            self._on_latency(f"{method} {path.split('/')[1]}", time.perf_counter() - t0)
        if resp.status_code >= 400:
            code, msg = "unknown", resp.text[:300]
            try:
                err = resp.json().get("error", {})
                code, msg = err.get("code", code), err.get("message", msg)
            except Exception:  # noqa: BLE001 - non-JSON error body
                pass
            raise KalshiAPIError(resp.status_code, code, msg, path)
        if resp.status_code == 204 or not resp.content:
            return {}
        return resp.json()

    # ---- market data (public) -------------------------------------------------
    async def get_markets(self, **params: Any) -> dict[str, Any]:
        return await self._request("GET", "/markets", params=params, auth=False)

    async def list_series_markets(self, series: str, status: str | None = "open", limit: int = 200) -> list[dict]:
        out: list[dict] = []
        cursor = None
        while True:
            r = await self.get_markets(series_ticker=series, status=status, limit=limit, cursor=cursor)
            out.extend(r.get("markets", []))
            cursor = r.get("cursor")
            if not cursor:
                return out

    async def get_market(self, ticker: str) -> dict[str, Any]:
        return (await self._request("GET", f"/markets/{ticker}", auth=False))["market"]

    async def get_orderbook(self, ticker: str) -> dict[str, Any]:
        return await self._request("GET", f"/markets/{ticker}/orderbook", auth=False)

    async def get_series(self, series: str) -> dict[str, Any]:
        return (await self._request("GET", f"/series/{series}", auth=False))["series"]

    async def get_exchange_status(self) -> dict[str, Any]:
        return await self._request("GET", "/exchange/status", auth=False)

    async def get_exchange_schedule(self) -> dict[str, Any]:
        return await self._request("GET", "/exchange/schedule", auth=False)

    # ---- portfolio (authenticated) --------------------------------------------
    async def create_order(self, order: OrderRequest) -> dict[str, Any]:
        """V2 create. 201 = accepted; for IOC, fill_count/remaining_count are final."""
        return await self._request("POST", "/portfolio/events/orders", body=order.to_v2_body())

    async def cancel_order(self, order_id: str, ticker: str) -> dict[str, Any]:
        # market_ticker lets Kalshi route to the right shard; order_id alone cannot.
        return await self._request(
            "DELETE", f"/portfolio/events/orders/{order_id}", params={"market_ticker": ticker}
        )

    async def cancel_all_orders(self) -> dict[str, Any]:
        return await self._request("DELETE", "/portfolio/events/orders")

    async def get_order(self, order_id: str) -> dict[str, Any]:
        return (await self._request("GET", f"/portfolio/orders/{order_id}"))["order"]

    async def get_orders(self, **params: Any) -> list[dict]:
        return (await self._request("GET", "/portfolio/orders", params=params)).get("orders", [])

    async def find_order_by_client_id(self, ticker: str, client_order_id: str) -> dict | None:
        for o in await self.get_orders(ticker=ticker, limit=200):
            if o.get("client_order_id") == client_order_id:
                return o
        return None

    async def get_positions(self, **params: Any) -> list[dict]:
        r = await self._request("GET", "/portfolio/positions", params=params)
        return r.get("market_positions", [])

    async def get_fills(self, **params: Any) -> list[dict]:
        return (await self._request("GET", "/portfolio/fills", params=params)).get("fills", [])

    async def get_balance(self) -> dict[str, Any]:
        return await self._request("GET", "/portfolio/balance")

    async def get_settlements(self, **params: Any) -> list[dict]:
        return (await self._request("GET", "/portfolio/settlements", params=params)).get(
            "settlements", []
        )
