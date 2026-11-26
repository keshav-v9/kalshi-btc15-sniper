"""Shared spot-feed types and the resilient websocket runner.

Each venue adapter is a small class with a URL, subscribe messages and a pure
``parse(msg, recv_ns) -> list[TopOfBook]``. Adapters may keep state (e.g. Gemini
sends one side at a time) and must clear it in ``reset()``, which the runner
calls on every reconnect.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import orjson
import websockets

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TopOfBook:
    venue: str
    bid: float
    bid_sz: float
    ask: float
    ask_sz: float
    src_ts_ms: int | None
    recv_ns: int

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2


def iso_to_ms(s: str) -> int:
    # Venues send up to nanosecond precision; trim to microseconds for fromisoformat.
    s = s.replace("Z", "+00:00")
    if "." in s:
        head, rest = s.split(".", 1)
        frac, tz = rest[: rest.index("+")], rest[rest.index("+") :]
        s = f"{head}.{frac[:6]}{tz}"
    return int(datetime.fromisoformat(s).timestamp() * 1000)


class SpotAdapter:
    name: str = ""
    url: str = ""

    def subscribe_messages(self) -> list[dict[str, Any]]:
        return []

    def parse(self, msg: Any, recv_ns: int) -> list[TopOfBook]:
        raise NotImplementedError

    def reply(self, msg: Any) -> dict[str, Any] | None:
        """Optional protocol-level response (heartbeats)."""
        return None

    def reset(self) -> None:
        return None

    @staticmethod
    def valid(bid: float, ask: float) -> bool:
        return bid > 0 and ask > 0 and ask >= bid


async def run_spot_feed(
    adapter: SpotAdapter,
    on_raw: Callable[[bytes, int], None] | None = None,
    on_tob: Callable[[TopOfBook], None] | None = None,
    on_state: Callable[[str, bool], None] | None = None,
    stop: asyncio.Event | None = None,
) -> None:
    """Connect forever with exponential backoff; one adapter per task/process."""
    stop = stop or asyncio.Event()
    backoff = 1.0
    while not stop.is_set():
        adapter.reset()
        try:
            async with websockets.connect(adapter.url, max_size=None, open_timeout=10, ping_interval=20) as ws:
                if adapter.name == "cryptocom":
                    await asyncio.sleep(1.0)  # crypto.com asks for a 1 s pause before the first request
                for m in adapter.subscribe_messages():
                    await ws.send(orjson.dumps(m).decode())
                if on_state:
                    on_state(adapter.name, True)
                backoff = 1.0
                async for raw in ws:
                    recv_ns = time.time_ns()
                    raw_b = raw.encode() if isinstance(raw, str) else raw
                    if on_raw:
                        on_raw(raw_b, recv_ns)
                    try:
                        msg = orjson.loads(raw_b)
                    except orjson.JSONDecodeError:
                        continue
                    r = adapter.reply(msg)
                    if r is not None:
                        await ws.send(orjson.dumps(r).decode())
                    if on_tob:
                        for tob in adapter.parse(msg, recv_ns):
                            on_tob(tob)
                    if stop.is_set():
                        break
        except (TimeoutError, OSError, websockets.WebSocketException) as e:
            log.warning("%s feed disconnected: %s", adapter.name, e)
        if on_state:
            on_state(adapter.name, False)
        if not stop.is_set():
            await asyncio.sleep(backoff * (1 + random.random() * 0.25))
            backoff = min(backoff * 2, 30.0)
