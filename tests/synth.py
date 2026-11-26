"""Synthetic recorded data in real wire formats, for replay tests.

Three spot venues (Coinbase/Kraken/Bitstamp message shapes) follow a shared
random walk with tiny venue noise; Kalshi books are priced off the *naive*
spot-at-close model (sd = sigma*sqrt(secs_left)), so the settlement-aware model
sees edge in the final minute. Results come from the true 60 s average of the
median mid, exactly how the proxy computes it.
"""

from __future__ import annotations

import math
import statistics
from datetime import UTC, datetime

import numpy as np
import orjson
from scipy.stats import norm

NS = 1_000_000_000


def iso(ns: int) -> str:
    return datetime.fromtimestamp(ns / NS, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def market(ticker: str, open_s: int, close_s: int, strike: float, result: str | None = None) -> dict:
    return {
        "ticker": ticker, "open_time": iso(open_s * NS)[:19] + "Z", "close_time": iso(close_s * NS)[:19] + "Z",
        "floor_strike": strike, "strike_type": "greater_or_equal", "status": "finalized" if result else "active",
        "result": result or "", "expiration_value": "",
        "price_ranges": [{"start": "0.0000", "end": "0.1000", "step": "0.0010"},
                         {"start": "0.1000", "end": "0.9000", "step": "0.0100"},
                         {"start": "0.9000", "end": "1.0000", "step": "0.0010"}],
    }


def generate(seed: int = 1, n_windows: int = 3, sigma: float = 3.0, start_s: int = 1_796_000_400) -> list[tuple[int, str, bytes]]:
    rng = np.random.default_rng(seed)
    warm = 20 * 60
    t0 = start_s - warm  # first window opens at start_s
    end = start_s + n_windows * 900 + 30
    events: list[tuple[int, str, bytes]] = []
    px = 60_000.0
    mids_by_sec: dict[int, float] = {}
    seq = 0
    strikes: dict[str, float] = {}
    windows = [(f"KXBTC15M-SYN-{i}", start_s + i * 900, start_s + (i + 1) * 900) for i in range(n_windows)]
    venues = ("coinbase", "kraken", "bitstamp")
    for sec in range(t0, end):
        # spot: two ticks per second per venue
        for half in (0, 1):
            px += rng.normal(0, sigma / math.sqrt(2))
            ns = sec * NS + half * 500_000_000 + 1_000_000
            for j, v in enumerate(venues):
                mid = px + rng.normal(0, 0.3)
                bid, ask = round(mid - 0.5, 2), round(mid + 0.5, 2)
                if v == "coinbase":
                    m = {"type": "ticker", "product_id": "BTC-USD", "best_bid": str(bid), "best_bid_size": "1",
                         "best_ask": str(ask), "best_ask_size": "1", "time": iso(ns)}
                elif v == "kraken":
                    m = {"channel": "ticker", "type": "update", "data": [{"symbol": "BTC/USD", "bid": bid, "bid_qty": 1,
                                                                          "ask": ask, "ask_qty": 1, "timestamp": iso(ns)}]}
                else:
                    m = {"event": "data", "channel": "order_book_btcusd",
                         "data": {"bids": [[str(bid), "1"]], "asks": [[str(ask), "1"]], "microtimestamp": str(ns // 1000)}}
                events.append((ns + j * 1000, v, orjson.dumps(m)))
        # the proxy samples each whole second from the latest ticks before it
        last = [e for e in events[-6:]]
        mids = []
        for _ns, v, raw in last[3:]:
            m = orjson.loads(raw)
            if v == "coinbase":
                mids.append((float(m["best_bid"]) + float(m["best_ask"])) / 2)
            elif v == "kraken":
                mids.append((m["data"][0]["bid"] + m["data"][0]["ask"]) / 2)
            else:
                mids.append((float(m["data"]["bids"][0][0]) + float(m["data"]["asks"][0][0])) / 2)
        mids_by_sec[sec + 1] = statistics.median(mids)
        for tk, o, c in windows:
            ns = sec * NS + 700_000_000
            if sec == o - 300:
                tbd = market(tk, o, c, 0.0)
                tbd.pop("floor_strike")
                events.append((ns, "kalshi", orjson.dumps({"type": "rest_market", "msg": tbd})))
            if sec == o:
                k = round(statistics.fmean(mids_by_sec[s] for s in range(o - 59, o + 1)), 2)
                strikes[tk] = k
                events.append((ns, "kalshi", orjson.dumps({"type": "rest_market", "msg": market(tk, o, c, k)})))
            if o <= sec < c and tk in strikes:
                left = c - (sec + 0.7)
                p = float(norm.cdf((px - strikes[tk]) / (sigma * math.sqrt(max(left, 1)))))
                yb = min(max(round(p * 100) - 1, 1), 98) / 100
                seq += 1
                snap = {"type": "orderbook_snapshot", "sid": 1, "seq": seq,
                        "msg": {"market_ticker": tk, "yes_dollars_fp": [[f"{yb:.4f}", "500.00"]],
                                "no_dollars_fp": [[f"{yb + 0.01:.4f}", "500.00"]]}}  # yes-leg: YES ask = yb+0.01
                events.append((ns, "kalshi", orjson.dumps(snap)))
            if sec == c + 3 and tk in strikes:
                avg = statistics.fmean(mids_by_sec[s] for s in range(c - 59, c + 1))
                res = "yes" if avg >= strikes[tk] else "no"
                mk = market(tk, o, c, strikes[tk], res)
                mk["expiration_value"] = f"{avg:.2f}"
                events.append((ns, "kalshi", orjson.dumps({"type": "rest_market", "msg": mk})))
    events.sort(key=lambda e: (e[0], e[1]))
    return events
