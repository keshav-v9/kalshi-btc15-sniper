"""Crypto.com Exchange ticker channel (BTC_USD). Must answer heartbeats."""

from __future__ import annotations

from typing import Any

from sniper.feeds.spot.base import SpotAdapter, TopOfBook


class CryptoCom(SpotAdapter):
    name = "cryptocom"
    url = "wss://stream.crypto.com/exchange/v1/market"

    def subscribe_messages(self) -> list[dict[str, Any]]:
        return [{"id": 1, "method": "subscribe", "params": {"channels": ["ticker.BTC_USD"]}}]

    def reply(self, msg: Any) -> dict[str, Any] | None:
        if isinstance(msg, dict) and msg.get("method") == "public/heartbeat":
            return {"id": msg.get("id"), "method": "public/respond-heartbeat"}
        return None

    def parse(self, msg: Any, recv_ns: int) -> list[TopOfBook]:
        if not isinstance(msg, dict) or msg.get("method") != "subscribe":
            return []
        res = msg.get("result") or {}
        if res.get("channel") != "ticker" or res.get("instrument_name") != "BTC_USD":
            return []
        out = []
        for d in res.get("data") or []:
            if not d.get("b") or not d.get("k"):
                continue
            bid, ask = float(d["b"]), float(d["k"])
            if self.valid(bid, ask):
                out.append(TopOfBook(self.name, bid, float(d.get("bs") or 0), ask, float(d.get("ks") or 0), d.get("t"), recv_ns))
        return out
