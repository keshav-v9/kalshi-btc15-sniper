"""Nightly job: raw JSONL.zst -> Parquet tables partitioned by date (and venue).

Tables: kalshi_book, kalshi_trades, brti, markets, spot_book_top. Parsing reuses
the live parsers (sniper.units, spot adapters, parse_brti_message), so analysis
sees exactly what the bot sees. Backtests replay the raw files directly.

    uv run python -m recorder.to_parquet --date 2026-12-01
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

import orjson
import pyarrow as pa
import pyarrow.parquet as pq

from sniper.feeds.spot import ADAPTERS
from sniper.index.proxy import parse_brti_message
from sniper.rawio import read_venue
from sniper.units import parse_count, parse_price


def kalshi_rows(data_dir: str, date: str) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    for recv_ns, raw in read_venue(data_dir, "kalshi", date, date):
        m = orjson.loads(raw)
        typ = m.get("type")
        b = m.get("msg") or {}
        if typ == "orderbook_snapshot":
            for side, key in (("yes", "yes_dollars_fp"), ("no", "no_dollars_fp")):
                for p, q in b.get(key) or []:
                    pp = parse_price(p) if side == "yes" else 10_000 - parse_price(p)  # use_yes_price=True
                    out["kalshi_book"].append({"ticker": b["market_ticker"], "recv_ts_ns": recv_ns, "seq": m.get("seq"),
                                               "side": side, "price_pp": pp, "delta_cc": parse_count(q), "is_snapshot": True})
        elif typ == "orderbook_delta":
            side = b["side"]
            pp = parse_price(b["price_dollars"])
            out["kalshi_book"].append({"ticker": b["market_ticker"], "recv_ts_ns": recv_ns, "seq": m.get("seq"),
                                       "side": side, "price_pp": pp if side == "yes" else 10_000 - pp,
                                       "delta_cc": parse_count(b["delta_fp"]), "is_snapshot": False})
        elif typ == "trade":
            out["kalshi_trades"].append({"ticker": b.get("market_ticker"), "recv_ts_ns": recv_ns,
                                         "trade_id": b.get("trade_id"), "yes_price_pp": parse_price(b["yes_price_dollars"]),
                                         "count_cc": parse_count(b["count_fp"]),
                                         "taker_side": b.get("taker_outcome_side") or b.get("taker_side")})
        elif typ in ("cfbenchmarks_value", "cfbenchmarks_value_5hz"):
            r = parse_brti_message(m)
            if r:
                out["brti"].append({"src_ts_ms": r[0], "value": r[1], "recv_ts_ns": recv_ns})
        elif typ == "rest_market":
            mk = b
            out["markets"].append({
                "ticker": mk.get("ticker"), "recv_ts_ns": recv_ns, "open_time": mk.get("open_time"),
                "close_time": mk.get("close_time"), "target_K": mk.get("floor_strike"), "status": mk.get("status"),
                "result": mk.get("result") or None, "settle_value": mk.get("expiration_value") or None,
            })
    return out


def spot_rows(data_dir: str, date: str) -> list[dict]:
    rows = []
    for venue, cls in ADAPTERS.items():
        ad = cls()
        for recv_ns, raw in read_venue(data_dir, venue, date, date):
            for t in ad.parse(orjson.loads(raw), recv_ns):
                rows.append({"venue": venue, "recv_ts_ns": recv_ns, "src_ts_ms": t.src_ts_ms, "bid": t.bid,
                             "bid_sz": t.bid_sz, "ask": t.ask, "ask_sz": t.ask_sz})
    return rows


def write(rows: list[dict], path: Path) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows), path, compression="zstd")


def convert(data_dir: str, date: str) -> dict[str, int]:
    base = Path(data_dir) / "parquet"
    counts = {}
    for table, rows in kalshi_rows(data_dir, date).items():
        if table == "markets":  # keep the latest snapshot per ticker
            latest: dict[str, dict] = {}
            for r in rows:
                latest[r["ticker"]] = r
            rows = list(latest.values())
        write(rows, base / table / f"date={date}" / "part.parquet")
        counts[table] = len(rows)
    sp = spot_rows(data_dir, date)
    by_venue: dict[str, list[dict]] = defaultdict(list)
    for r in sp:
        by_venue[r["venue"]].append(r)
    for v, rows in by_venue.items():
        write(rows, base / "spot_book_top" / f"venue={v}" / f"date={date}" / "part.parquet")
    counts["spot_book_top"] = len(sp)
    return counts


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="data")
    yesterday = (datetime.now(tz=UTC) - timedelta(days=1)).strftime("%Y-%m-%d")
    ap.add_argument("--date", default=yesterday)
    a = ap.parse_args()
    print(convert(a.data_dir, a.date))
