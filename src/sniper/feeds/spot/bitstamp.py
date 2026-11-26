"""Bitstamp live order book (top 100 levels per message); we use the top level."""

from __future__ import annotations

from typing import Any

from sniper.feeds.spot.base import SpotAdapter, TopOfBook


class Bitstamp(SpotAdapter):
    name = "bitstamp"
    url = "wss://ws.bitstamp.net"

    def subscribe_messages(self) -> list[dict[str, Any]]:
        return [{"event": "bts:subscribe", "data": {"channel": "order_book_btcusd"}}]

    def parse(self, msg: Any, recv_ns: int) -> list[TopOfBook]:
        if not isinstance(msg, dict) or msg.get("event") != "data":
            return []
        d = msg.get("data") or {}
        bids, asks = d.get("bids") or [], d.get("asks") or []
        if not bids or not asks:
            return []
        bid, ask = float(bids[0][0]), float(asks[0][0])
        if not self.valid(bid, ask):
            return []
        ts = int(d["microtimestamp"]) // 1000 if d.get("microtimestamp") else None
        return [TopOfBook(self.name, bid, float(bids[0][1]), ask, float(asks[0][1]), ts, recv_ns)]
