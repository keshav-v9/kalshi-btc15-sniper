"""Bullish level-1 order book (BTCUSD, USD quote)."""

from __future__ import annotations

from typing import Any

from sniper.feeds.spot.base import SpotAdapter, TopOfBook


class Bullish(SpotAdapter):
    name = "bullish"
    url = "wss://api.exchange.bullish.com/trading-api/v1/market-data/orderbook"

    def subscribe_messages(self) -> list[dict[str, Any]]:
        return [
            {
                "jsonrpc": "2.0",
                "type": "command",
                "method": "subscribe",
                "params": {"topic": "l1Orderbook", "symbol": "BTCUSD"},
                "id": "1",
            }
        ]

    def parse(self, msg: Any, recv_ns: int) -> list[TopOfBook]:
        if not isinstance(msg, dict) or msg.get("dataType") != "V1TALevel1":
            return []
        d = msg.get("data") or {}
        if d.get("symbol") != "BTCUSD" or not d.get("bid") or not d.get("ask"):
            return []
        bid, ask = float(d["bid"][0]), float(d["ask"][0])
        if not self.valid(bid, ask):
            return []
        ts = int(d["timestamp"]) if d.get("timestamp") else None
        return [TopOfBook(self.name, bid, float(d["bid"][1]), ask, float(d["ask"][1]), ts, recv_ns)]
