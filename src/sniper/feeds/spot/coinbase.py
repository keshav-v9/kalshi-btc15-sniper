"""Coinbase Exchange BTC-USD ticker channel (best bid/ask on every trade)."""

from __future__ import annotations

from typing import Any

from sniper.feeds.spot.base import SpotAdapter, TopOfBook, iso_to_ms


class Coinbase(SpotAdapter):
    name = "coinbase"
    url = "wss://ws-feed.exchange.coinbase.com"

    def subscribe_messages(self) -> list[dict[str, Any]]:
        return [{"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["ticker"]}]

    def parse(self, msg: Any, recv_ns: int) -> list[TopOfBook]:
        if not isinstance(msg, dict) or msg.get("type") != "ticker" or msg.get("product_id") != "BTC-USD":
            return []
        bid, ask = float(msg["best_bid"]), float(msg["best_ask"])
        if not self.valid(bid, ask):
            return []
        ts = iso_to_ms(msg["time"]) if msg.get("time") else None
        return [TopOfBook(self.name, bid, float(msg["best_bid_size"]), ask, float(msg["best_ask_size"]), ts, recv_ns)]
