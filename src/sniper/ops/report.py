"""Daily report from the ledger: windows seen, trades, fill rate, net cents per
contract, cumulative P&L, proxy-match rate and order-ack latency percentiles.

    uv run python -m sniper.ops.report --date 2026-12-01
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime, timedelta

import numpy as np

from sniper.ledger.store import Ledger


def _day_bounds(day: str) -> tuple[int, int]:
    d = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC)
    return int(d.timestamp()), int((d + timedelta(days=1)).timestamp())


def proxy_match(ledger: Ledger, lo: int, hi: int, min_gap_usd: float = 5.0) -> tuple[int, int, float | None]:
    """Compare the closing 60 s average of recorded index prints with Kalshi results.

    Returns (matches, compared, proxy error std vs Kalshi's settle value) over
    windows where |proxy avg - K| > min_gap_usd.
    """
    rows = ledger.query("SELECT ticker, close_ts, target_K, result, settle_value FROM markets "
                        "WHERE close_ts >= ? AND close_ts < ? AND result IS NOT NULL", (lo, hi))
    match = n = 0
    errs = []
    for _t, close_ts, k, result, sv in rows:
        prints = [r[0] for r in ledger.query("SELECT value FROM proxy_index WHERE ts_sec > ? AND ts_sec <= ?",
                                             (close_ts - 60, close_ts))]
        if len(prints) < 55:
            continue
        avg = sum(prints) / len(prints)
        try:
            if sv not in (None, "", "None"):
                errs.append(avg - float(sv))
        except ValueError:
            pass
        if abs(avg - k) <= min_gap_usd:
            continue
        n += 1
        match += (("yes" if avg >= k else "no") == result)
    return match, n, (float(np.std(errs)) if len(errs) > 1 else None)


def daily_report(ledger: Ledger, day: str, ack_ms: list[float] | None = None) -> str:
    lo, hi = _day_bounds(day)
    windows = ledger.query("SELECT COUNT(*) FROM markets WHERE close_ts >= ? AND close_ts < ?", (lo, hi))[0][0]
    orders = ledger.query("SELECT COUNT(*) FROM intents WHERE ts_ns >= ? AND ts_ns < ?", (lo * 10**9, hi * 10**9))[0][0]
    st = ledger.query("SELECT pnl_usd, filled_cc FROM settlements WHERE close_ts >= ? AND close_ts < ? AND filled_cc > 0",
                      (lo, hi))
    pnl = sum(r[0] for r in st)
    contracts = sum(r[1] for r in st) / 100
    cum = ledger.query("SELECT COALESCE(SUM(pnl_usd), 0) FROM settlements")[0][0]
    m, n, delta = proxy_match(ledger, lo, hi)
    lines = [
        f"Daily report {day}",
        f"windows seen {windows}, orders {orders}, trades {len(st)}, fill rate {len(st) / orders:.0%}" if orders
        else f"windows seen {windows}, orders 0, trades {len(st)}",
        f"net {100 * pnl / contracts:.2f} c/contract on {contracts:.0f} contracts, day P&L ${pnl:.2f}" if contracts
        else "no fills",
        f"cumulative P&L ${cum:.2f}",
        f"proxy match {m}/{n}" + (f" ({m / n:.1%})" if n else "") + (f", proxy error sd ${delta:.2f}" if delta else ""),
    ]
    if ack_ms:
        lines.append(f"order ack p50 {np.percentile(ack_ms, 50):.0f} ms, p99 {np.percentile(ack_ms, 99):.0f} ms")
    return "\n".join(lines)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--ledger", default="data/ledger.sqlite")
    ap.add_argument("--date", default=(datetime.now(tz=UTC) - timedelta(days=1)).strftime("%Y-%m-%d"))
    a = ap.parse_args()
    print(daily_report(Ledger(a.ledger), a.date))
