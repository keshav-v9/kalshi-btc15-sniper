"""Record one spot venue's raw websocket stream. Run one process per venue:

    uv run python -m recorder.record_spot --venue coinbase

so a crashing feed never stops the others (systemd: recorder-spot@<venue>).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal

from sniper.config import load_config
from sniper.feeds.spot import ADAPTERS
from sniper.feeds.spot.base import run_spot_feed
from sniper.rawio import RawWriter


async def main(venue: str, config: str) -> None:
    cfg = load_config(config)
    adapter = ADAPTERS[venue]()
    writer = RawWriter(cfg.paths.data_dir, venue)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for s in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(s, stop.set)

    def on_state(name: str, up: bool) -> None:
        logging.info("%s %s", name, "connected" if up else "disconnected")

    try:
        await run_spot_feed(adapter, on_raw=writer.write, on_state=on_state, stop=stop)
    finally:
        writer.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--venue", required=True, choices=sorted(ADAPTERS))
    ap.add_argument("--config", default="config/default.yaml")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(main(a.venue, a.config))
