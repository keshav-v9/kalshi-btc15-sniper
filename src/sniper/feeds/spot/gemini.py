"""Gemini v1 market data with top_of_book=true. Each event updates one side, so
the adapter keeps the latest bid and ask and emits once both are known."""

from __future__ import annotations

from typing import Any

from sniper.feeds.spot.base import SpotAdapter, TopOfBook


class Gemini(SpotAdapter):
    name = "gemini"
    url = "wss://api.gemini.com/v1/marketdata/BTCUSD?top_of_book=true&bids=true&offers=true&trades=false"

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._bid: tuple[float, float] | None = None
        self._ask: tuple[float, float] | None = None

    def parse(self, msg: Any, recv_ns: int) -> list[TopOfBook]:
        if not isinstance(msg, dict) or msg.get("type") != "update":
            return []
        for ev in msg.get("events") or []:
            if ev.get("type") != "change":
                continue
            lvl = (float(ev["price"]), float(ev["remaining"]))
            if ev.get("side") == "bid":
                self._bid = lvl
            elif ev.get("side") == "ask":
                self._ask = lvl
        if self._bid is None or self._ask is None or not self.valid(self._bid[0], self._ask[0]):
            return []
        return [TopOfBook(self.name, self._bid[0], self._bid[1], self._ask[0], self._ask[1], msg.get("timestampms"), recv_ns)]
