"""Kraken v2 ticker channel with event_trigger=bbo (fires on every best bid/offer change)."""

from __future__ import annotations

from typing import Any

from sniper.feeds.spot.base import SpotAdapter, TopOfBook, iso_to_ms


class Kraken(SpotAdapter):
    name = "kraken"
    url = "wss://ws.kraken.com/v2"

    def subscribe_messages(self) -> list[dict[str, Any]]:
        return [{"method": "subscribe", "params": {"channel": "ticker", "symbol": ["BTC/USD"], "event_trigger": "bbo"}}]

    def parse(self, msg: Any, recv_ns: int) -> list[TopOfBook]:
        if not isinstance(msg, dict) or msg.get("channel") != "ticker":
            return []
        out = []
        for d in msg.get("data") or []:
            if d.get("symbol") != "BTC/USD":
                continue
            bid, ask = float(d["bid"]), float(d["ask"])
            if self.valid(bid, ask):
                ts = iso_to_ms(d["timestamp"]) if d.get("timestamp") else None
                out.append(TopOfBook(self.name, bid, float(d["bid_qty"]), ask, float(d["ask_qty"]), ts, recv_ns))
        return out
