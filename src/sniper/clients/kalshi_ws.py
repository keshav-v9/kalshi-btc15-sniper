"""Kalshi websocket: auth handshake, subscriptions, sequence checks, reconnect.

Two layers:
* ``KalshiBookHandler`` — pure message -> order-book logic (used live, in replay
  and in tests). Subscriptions request ``use_yes_price: true`` (Kalshi's
  announced future default), so NO-side levels arrive in YES-leg prices and are
  converted here to NO prices.
* ``KalshiWS`` — the network loop. Signs ``timestamp + GET + /trade-api/ws/v2``,
  resubscribes after every reconnect (sids do not survive), tracks ``seq`` per
  sid and asks for fresh snapshots on a gap.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any

import orjson
import websockets

from sniper.book.orderbook import OrderBook
from sniper.clients.auth import Signer
from sniper.config import WS_SIGN_PATH
from sniper.units import PP_PER_DOLLAR, parse_count, parse_price

log = logging.getLogger(__name__)

SEQ_CHANNELS = {"orderbook_snapshot", "orderbook_delta"}


def _no_from_yes_leg(yes_pp: int) -> int:
    return PP_PER_DOLLAR - yes_pp


class KalshiBookHandler:
    """Applies orderbook_snapshot / orderbook_delta messages to OrderBooks."""

    def __init__(self, use_yes_price: bool = True) -> None:
        self.books: dict[str, OrderBook] = {}
        self.use_yes_price = use_yes_price

    def book(self, ticker: str) -> OrderBook:
        if ticker not in self.books:
            self.books[ticker] = OrderBook(ticker)
        return self.books[ticker]

    def _no_pp(self, raw: str) -> int:
        p = parse_price(raw)
        return _no_from_yes_leg(p) if self.use_yes_price else p

    def handle(self, msg: dict[str, Any], recv_ns: int) -> str | None:
        """Apply a message. Returns the ticker it touched, if any."""
        typ = msg.get("type")
        body = msg.get("msg") or {}
        if typ == "orderbook_snapshot":
            t = body["market_ticker"]
            yes = [(parse_price(p), parse_count(q)) for p, q in body.get("yes_dollars_fp") or []]
            no = [(self._no_pp(p), parse_count(q)) for p, q in body.get("no_dollars_fp") or []]
            self.book(t).apply_snapshot(yes, no, recv_ns)
            return t
        if typ == "orderbook_delta":
            t = body["market_ticker"]
            side = body["side"]
            price = parse_price(body["price_dollars"]) if side == "yes" else self._no_pp(body["price_dollars"])
            self.book(t).apply_delta(side, price, parse_count(body["delta_fp"]), recv_ns)
            return t
        return None

    def apply_rest_snapshot(self, ticker: str, resp: dict[str, Any], recv_ns: int) -> None:
        """REST GET /markets/{t}/orderbook lists NO bids in NO prices."""
        ob = resp.get("orderbook_fp") or {}
        yes = [(parse_price(p), parse_count(q)) for p, q in ob.get("yes_dollars") or []]
        no = [(parse_price(p), parse_count(q)) for p, q in ob.get("no_dollars") or []]
        self.book(ticker).apply_snapshot(yes, no, recv_ns)

    def invalidate_all(self) -> None:
        for b in self.books.values():
            b.invalidate()


class SeqTracker:
    """Per-sid sequence continuity. Returns False on a gap."""

    def __init__(self) -> None:
        self.last: dict[int, int] = {}

    def check(self, sid: int, seq: int) -> bool:
        prev = self.last.get(sid)
        self.last[sid] = seq
        return prev is None or seq == prev + 1

    def reset(self) -> None:
        self.last.clear()


MessageCallback = Callable[[dict[str, Any], bytes, int], Awaitable[None] | None]


class KalshiWS:
    """Resilient websocket connection with tracked subscriptions.

    ``on_message(msg, raw, recv_ns)`` receives every data message. ``on_gap()`` is
    called when an orderbook sequence gap is found (books must be invalidated).
    ``connected`` and ``last_msg_ns`` feed the risk guard's dead-socket check.
    """

    def __init__(
        self,
        url: str,
        signer: Signer | None,
        on_message: MessageCallback,
        on_gap: Callable[[], None] | None = None,
        on_state: Callable[[bool], None] | None = None,
        update_interval_ms: int = 0,
        idle_timeout_s: float | None = 15.0,
    ) -> None:
        self.url = url
        # A socket can stay open (pings answered) while the server has silently dropped
        # every subscription, e.g. after exchange maintenance. BRTI alone arrives every
        # second, so this much silence means the feed is dead: reconnect and resubscribe.
        self.idle_timeout_s = idle_timeout_s
        self.signer = signer
        self.on_message = on_message
        self.on_gap = on_gap
        self.on_state = on_state
        self.update_interval_ms = update_interval_ms
        self.book_tickers: set[str] = set()
        self.extra_channels: list[dict[str, Any]] = []  # e.g. fill, user_orders, lifecycle, BRTI
        self.connected = False
        self.last_msg_ns = 0
        self._ws: Any = None
        self._next_id = 1
        self._sids: dict[str, int] = {}  # channel -> sid
        self._seq = SeqTracker()
        self._stop = asyncio.Event()

    # ---- commands ---------------------------------------------------------------
    async def _send(self, cmd: str, params: dict[str, Any]) -> None:
        if self._ws is None:
            return
        msg = {"id": self._next_id, "cmd": cmd, "params": params}
        self._next_id += 1
        await self._ws.send(orjson.dumps(msg).decode())

    async def add_book_markets(self, tickers: list[str]) -> None:
        new = [t for t in tickers if t not in self.book_tickers]
        self.book_tickers.update(new)
        if not new or self._ws is None:
            return
        sid = self._sids.get("orderbook_delta")
        if sid is None:
            await self._subscribe_books(new)
        else:
            await self._send("update_subscription", {"sids": [sid], "market_tickers": new, "action": "add_markets"})
        await self._update_market_channels(new, "add_markets")

    async def remove_book_markets(self, tickers: list[str]) -> None:
        gone = [t for t in tickers if t in self.book_tickers]
        self.book_tickers.difference_update(gone)
        sid = self._sids.get("orderbook_delta")
        if gone and sid is not None:
            await self._send("update_subscription", {"sids": [sid], "market_tickers": gone, "action": "delete_markets"})
        await self._update_market_channels(gone, "delete_markets")

    async def _update_market_channels(self, tickers: list[str], action: str) -> None:
        sid = self._sids.get("trade")
        if tickers and sid is not None:
            await self._send("update_subscription", {"sids": [sid], "market_tickers": tickers, "action": action})

    async def request_snapshots(self) -> None:
        sid = self._sids.get("orderbook_delta")
        if sid is not None and self.book_tickers:
            await self._send(
                "update_subscription",
                {"sids": [sid], "market_tickers": sorted(self.book_tickers), "action": "get_snapshot"},
            )

    async def _subscribe_books(self, tickers: list[str]) -> None:
        params: dict[str, Any] = {
            "channels": ["orderbook_delta"],
            "market_tickers": tickers,
            "use_yes_price": True,
        }
        if self.update_interval_ms:
            params["update_interval_ms"] = self.update_interval_ms
        await self._send("subscribe", params)
        await self._send("subscribe", {"channels": ["trade"], "market_tickers": tickers})

    async def _subscribe_all(self) -> None:
        self._sids.clear()
        self._seq.reset()
        if self.book_tickers:
            await self._subscribe_books(sorted(self.book_tickers))
        for params in self.extra_channels:
            await self._send("subscribe", params)

    # ---- loop ---------------------------------------------------------------------
    def stop(self) -> None:
        self._stop.set()

    def _set_connected(self, v: bool) -> None:
        self.connected = v
        if self.on_state:
            self.on_state(v)

    async def run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            headers = self.signer.headers("GET", WS_SIGN_PATH) if self.signer else {}
            try:
                async with websockets.connect(
                    self.url, additional_headers=headers, max_size=None, ping_interval=10, ping_timeout=10
                ) as ws:
                    self._ws = ws
                    self._set_connected(True)
                    await self._subscribe_all()
                    while True:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=self.idle_timeout_s)
                        except TimeoutError:
                            log.warning("kalshi ws silent for %ss; reconnecting", self.idle_timeout_s)
                            break
                        backoff = 1.0  # only real data proves the connection healthy
                        recv_ns = time.time_ns()
                        self.last_msg_ns = recv_ns
                        raw_b = raw.encode() if isinstance(raw, str) else raw
                        msg = orjson.loads(raw_b)
                        await self._track(msg)
                        try:
                            res = self.on_message(msg, raw_b, recv_ns)
                            if asyncio.iscoroutine(res):
                                await res
                        except Exception:  # noqa: BLE001 - a handler bug must not kill the feed
                            log.exception("kalshi ws handler failed on %s", msg.get("type"))
                        if self._stop.is_set():
                            break
            except (TimeoutError, OSError, websockets.WebSocketException) as e:
                log.warning("kalshi ws disconnected: %s", e)
            finally:
                self._ws = None
                self._set_connected(False)
                if self.on_gap:
                    self.on_gap()  # books are stale after any disconnect
            if not self._stop.is_set():
                await asyncio.sleep(backoff * (1 + random.random() * 0.25))
                backoff = min(backoff * 2, 30.0)

    async def _track(self, msg: dict[str, Any]) -> None:
        typ = msg.get("type")
        if typ == "subscribed":
            body = msg.get("msg") or {}
            self._sids[body.get("channel", "")] = body.get("sid")
            return
        if typ == "error":
            log.error("kalshi ws error: %s", msg)
            return
        if typ == "unsubscribed":
            # Terminal channel errors end the subscription; resubscribe everything.
            await self._subscribe_all()
            return
        # Every message on the order-book sid consumes a seq number, including the `ok`
        # replies to add_markets/get_snapshot, so all of them must be counted.
        book_sid = self._sids.get("orderbook_delta")
        on_book = (typ in SEQ_CHANNELS) or (book_sid is not None and msg.get("sid") == book_sid)
        if on_book and "seq" in msg and not self._seq.check(msg["sid"], msg["seq"]):
            log.warning("orderbook seq gap on sid %s; resnapshotting", msg["sid"])
            if self.on_gap:
                self.on_gap()
            await self.request_snapshots()
