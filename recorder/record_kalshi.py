"""Record Kalshi KXBTC15M raw data: order books and trades for the current and
next windows (auto-rotating), market lifecycle events, the real BRTI value
(cfbenchmarks_value), and periodic REST market snapshots (target price K,
open/close times, results and expiration values) into the ``kalshi`` stream.

The websocket order book channel requires an API key (KALSHI_KEY_ID /
KALSHI_KEY_PATH). Without one, only the REST market snapshots are recorded.

    uv run python -m recorder.record_kalshi
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import time

from sniper.clients.auth import Signer
from sniper.clients.kalshi_rest import KalshiRest
from sniper.clients.kalshi_ws import KalshiWS
from sniper.config import load_config, load_dotenv
from sniper.engine import parse_ts
from sniper.rawio import RawWriter

log = logging.getLogger("record_kalshi")
BRTI_CHANNEL = {"channels": ["cfbenchmarks_value"], "index_ids": ["BRTI"]}
LIFECYCLE_CHANNEL = {"channels": ["market_lifecycle_v2"]}


def relevant(m: dict, now: float, horizon_s: float = 20 * 60) -> bool:
    """Markets open now or opening within the horizon, not yet closed."""
    try:
        return parse_ts(m["open_time"]) - horizon_s <= now < parse_ts(m["close_time"]) + 5
    except (KeyError, ValueError):
        return False


async def poll_markets(rest: KalshiRest, series: str, writer: RawWriter, ws: KalshiWS | None, stop: asyncio.Event) -> None:
    last_settled = 0.0
    while not stop.is_set():
        now = time.time()
        try:
            opened = await rest.list_series_markets(series, status="open")
            unopened = await rest.list_series_markets(series, status="unopened")
            for m in opened + unopened:
                writer.write_obj({"type": "rest_market", "msg": m}, time.time_ns())
            live = sorted({m["ticker"] for m in opened + unopened if relevant(m, now)})
            if ws is not None:
                await ws.add_book_markets(live)
                stale = [t for t in ws.book_tickers if t not in live]
                if stale:
                    await ws.remove_book_markets(stale)
            if now - last_settled > 120:  # results and expiration values for recently settled windows
                r = await rest.get_markets(series_ticker=series, status="settled", limit=20)
                for m in r.get("markets", []):
                    writer.write_obj({"type": "rest_market", "msg": m}, time.time_ns())
                last_settled = now
        except Exception as e:  # noqa: BLE001 - keep recording through API hiccups
            log.warning("market poll failed: %s", e)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=20)


async def main(config: str) -> None:
    load_dotenv()
    cfg = load_config(config)
    writer = RawWriter(cfg.paths.data_dir, "kalshi")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for s in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(s, stop.set)
    try:
        signer = Signer.from_env(lambda: time.time_ns() // 1_000_000)
    except RuntimeError as e:
        log.warning("%s: recording REST market snapshots only", e)
        signer = None
    rest = KalshiRest(cfg.rest_base, signer, rate_per_s=cfg.kalshi.rest_rate_per_s)
    ws = None
    tasks = []
    if signer is not None:
        ws = KalshiWS(cfg.ws_url, signer, on_message=lambda msg, raw, ns: writer.write(raw, ns),
                      on_state=lambda up: log.info("kalshi ws %s", "up" if up else "down"))
        ws.extra_channels = [LIFECYCLE_CHANNEL, BRTI_CHANNEL]
        tasks.append(asyncio.create_task(ws.run()))
    tasks.append(asyncio.create_task(poll_markets(rest, cfg.series, writer, ws, stop)))
    await stop.wait()
    if ws:
        ws.stop()
    for t in tasks:
        t.cancel()
    await rest.aclose()
    writer.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config/default.yaml")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(main(a.config))
