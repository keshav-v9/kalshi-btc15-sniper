"""Does a cheap side that creeps up in the first 5 minutes go on to reach 50c?

Hypothesis (from watching the markets): in the first 5 minutes of a 15-minute
window, if one side (Up or Down) is at or below 25c and then drifts upward with
back-and-forth wobbles, it eventually gets above 50c.

    uv run python -m sniper.research.trend_study --days 30

Data: Kalshi's public 1-minute candlesticks (bid/ask closes) for every settled
window of every 15-minute up/down coin series. Read-only, no auth, no orders.
Cached in data/research/candles/{series}.jsonl so reruns only fetch new windows.

Only minutes 1-5 decide the group (no look-ahead). Groups, all at or below 25c at
some minute in 1-5 and still below 50c at minute 5:
* ``wobbly_rise``: upward trend (OLS slope > 0, minute 5 above the low) with at
  least one down step and two up steps. This is the pattern being tested.
* ``steady_rise``: upward trend without any down step.
* ``no_rise``: everything else (flat or falling). The comparison group.

Outcomes: did the side's mid reach 50c in minutes 6-14, did it win at settlement,
and what a 10-contract buy at the minute-5 ask would have made (fees included),
both held to settlement and sold at the bid once the bid reached 50c.
"""

from __future__ import annotations

import argparse
import json
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from backtest.metrics import clustered_mean
from sniper.fees import fee_per_contract
from sniper.units import PP_PER_DOLLAR

REST = "https://external-api.kalshi.com/trade-api/v2"
SERIES = ("KXBTC15M", "KXETH15M", "KXSOL15M", "KXXRP15M", "KXDOGE15M", "KXBNB15M", "KXADA15M",
          "KXHYPE15M", "KXBCH15M", "KXZEC15M", "KXTON15M", "KXNEAR15M")
MAX_CANDLES = 10_000  # API limit per batch request: markets x minutes
LOT_CC = 1000  # 10 contracts
GROUPS = ("wobbly_rise", "steady_rise", "no_rise")
LOW, HALF = 0.25, 0.50


# ---- pure analysis -----------------------------------------------------------------

def side_series(mins: dict[int, tuple[float, float]], side: str) -> dict[int, tuple[float, float]]:
    """Minute -> (bid, ask) for one side. NO bid = 1 - YES ask, NO ask = 1 - YES bid."""
    if side == "yes":
        return dict(mins)
    return {k: (1 - a, 1 - b) for k, (b, a) in mins.items()}


def classify(mids: list[float]) -> str | None:
    """Group from the side's mids at minutes 1..5, or None if it never was cheap."""
    if len(mids) != 5 or min(mids) > LOW or mids[-1] >= HALF:
        return None
    slope = float(np.polyfit(np.arange(5), mids, 1)[0])
    steps = np.diff(mids)
    if slope > 0 and mids[-1] > min(mids):
        if (steps < 0).sum() >= 1 and (steps > 0).sum() >= 2:
            return "wobbly_rise"
        if (steps < 0).sum() == 0:
            return "steady_rise"
    return "no_rise"


def _filled(mins: dict[int, tuple[float, float]], last: int) -> dict[int, tuple[float, float]] | None:
    """Forward-fill minutes 1..last; None if minute 1 is missing or the book is empty."""
    out, prev = {}, None
    for k in range(1, last + 1):
        v = mins.get(k, prev)
        if v is None:
            return None
        out[k], prev = v, v
    return out


def window_outcomes(w: dict[str, Any]) -> list[dict]:
    """Zero, one or two signals (one per side) for one settled window."""
    mins = _filled({int(k): tuple(v) for k, v in w["mins"].items()}, 14)
    if mins is None or w["result"] not in ("yes", "no"):
        return []
    out = []
    for side in ("yes", "no"):
        s = side_series(mins, side)
        if any(not (0 <= b <= a <= 1) for b, a in s.values()):
            continue
        mids = [(s[k][0] + s[k][1]) / 2 for k in range(1, 6)]
        group = classify(mids)
        if group is None:
            continue
        ask = s[5][1]
        if not (0 < ask < 1):
            continue
        won = w["result"] == side
        fee_in = fee_per_contract(LOT_CC, round(ask * PP_PER_DOLLAR))
        hold = (1.0 if won else 0.0) - ask - fee_in
        reached = any((s[k][0] + s[k][1]) / 2 >= HALF for k in range(6, 15))
        exit_bid = next((s[k][0] for k in range(6, 15) if s[k][0] >= HALF), None)
        if exit_bid is None:
            tp = hold
        else:
            tp = exit_bid - ask - fee_in - fee_per_contract(LOT_CC, round(exit_bid * PP_PER_DOLLAR))
        out.append({"series": w["series"], "ticker": w["ticker"], "close_ts": w["close_ts"], "side": side,
                    "group": group, "mid1": mids[0], "mid5": mids[-1], "ask5": ask, "reached_50": reached,
                    "won": won, "pnl_hold_c": hold * 100, "pnl_tp_c": tp * 100})
    return out


LATE_ENTRIES = {"3:00": 12, "2:00": 13}  # time left -> minute whose closing quote we buy at
LATE_RULES = {"trend_1m": 1, "trend_3m": 3, "leader": 0}


def late_outcomes(w: dict[str, Any]) -> list[dict]:
    """Late entry: at 3:00 or 2:00 left, buy the side that is trending (or leading), hold to settlement.

    1-minute candles have no quote at exactly 2:30 left, so the two entries bracket it.
    ``trend_Nm`` buys whichever side's mid rose over the previous N minutes (skips if flat);
    ``leader`` buys whichever side is above 50c (the comparison).
    """
    mins = _filled({int(k): tuple(v) for k, v in w["mins"].items()}, 13)
    if mins is None or w["result"] not in ("yes", "no"):
        return []
    if any(not (0 <= b <= a <= 1) for b, a in mins.values()):
        return []
    mid = {k: (b + a) / 2 for k, (b, a) in mins.items()}
    out = []
    for entry, k in LATE_ENTRIES.items():
        for rule, lb in LATE_RULES.items():
            d = mid[k] - mid[k - lb] if lb else mid[k] - 0.5
            if abs(d) < 1e-9:
                continue
            side = "yes" if d > 0 else "no"
            ask = side_series(mins, side)[k][1]
            if not (0 < ask < 1):
                continue
            won = w["result"] == side
            pnl = (1.0 if won else 0.0) - ask - fee_per_contract(LOT_CC, round(ask * PP_PER_DOLLAR))
            out.append({"series": w["series"], "close_ts": w["close_ts"], "entry": entry, "rule": rule,
                        "ask": ask, "won": won, "pnl_c": pnl * 100})
    return out


def _late_stats(rows: list[dict]) -> dict:
    if not rows:
        return {"n": 0}
    by_slot: dict[int, list[float]] = defaultdict(list)
    for r in rows:
        by_slot[r["close_ts"]].append(r["pnl_c"])
    mean, se = clustered_mean(np.array([sum(v) for v in by_slot.values()]),
                              np.array([len(v) for v in by_slot.values()], dtype=float))
    return {"n": len(rows), "won": float(np.mean([r["won"] for r in rows])),
            "avg_ask": float(np.mean([r["ask"] for r in rows])), "pnl_c": mean, "pnl_c_se": se}


def summarize_late(windows: list[dict]) -> dict:
    rows = [o for w in windows for o in late_outcomes(w)]
    keys = [(r, e) for r in LATE_RULES for e in LATE_ENTRIES]
    overall = {f"{r}@{e}": _late_stats([x for x in rows if x["rule"] == r and x["entry"] == e]) for r, e in keys}
    per_coin = {s: {f"trend_3m@{e}": _late_stats([x for x in rows if x["series"] == s and x["rule"] == "trend_3m"
                                                  and x["entry"] == e]) for e in LATE_ENTRIES}
                for s in sorted({w["series"] for w in windows})}
    return {"overall": overall, "per_coin": per_coin}


def _stats(rows: list[dict]) -> dict:
    if not rows:
        return {"n": 0}
    # Coins move together, so windows closing at the same time are one cluster.
    by_slot: dict[int, list[dict]] = defaultdict(list)
    for r in rows:
        by_slot[r["close_ts"]].append(r)
    n = np.array([len(v) for v in by_slot.values()], dtype=float)
    res = {"n": len(rows), "reached_50": float(np.mean([r["reached_50"] for r in rows])),
           "won": float(np.mean([r["won"] for r in rows])),
           "avg_ask": float(np.mean([r["ask5"] for r in rows]))}
    for key in ("pnl_hold_c", "pnl_tp_c"):
        pnl = np.array([sum(r[key] for r in v) for v in by_slot.values()])
        mean, se = clustered_mean(pnl, n)
        res[key] = mean
        res[key + "_se"] = se
    return res


def summarize(windows: list[dict]) -> dict:
    sig = [o for w in windows for o in window_outcomes(w)]
    overall = {g: _stats([r for r in sig if r["group"] == g]) for g in GROUPS}
    per_coin = {}
    for s in sorted({w["series"] for w in windows}):
        per_coin[s] = {g: _stats([r for r in sig if r["group"] == g and r["series"] == s]) for g in GROUPS}
    ts = [w["close_ts"] for w in windows]
    return {"generated": datetime.now(tz=UTC).strftime("%Y-%m-%d %H:%M UTC"),
            "windows": len(windows), "coins": len(per_coin),
            "from": min(ts) if ts else None, "to": max(ts) if ts else None,
            "overall": overall, "per_coin": per_coin, "late": summarize_late(windows)}


# ---- rendering ------------------------------------------------------------------------

LABELS = {"wobbly_rise": "Creeping up with wobbles (your pattern)",
          "steady_rise": "Creeping up, no dips", "no_rise": "Not rising (comparison)"}


def _row(label: str, s: dict) -> str:
    if not s.get("n"):
        return f"| {label} | 0 | | | | | |"
    return (f"| {label} | {s['n']} | {s['reached_50']:.1%} | {s['won']:.1%} | {s['avg_ask'] * 100:.1f}c | "
            f"{s['pnl_hold_c']:+.2f}c (SE {s['pnl_hold_c_se']:.2f}) | {s['pnl_tp_c']:+.2f}c (SE {s['pnl_tp_c_se']:.2f}) |")


def to_markdown(res: dict) -> list[str]:
    span = (f"{datetime.fromtimestamp(res['from'], tz=UTC):%Y-%m-%d} to "
            f"{datetime.fromtimestamp(res['to'], tz=UTC):%Y-%m-%d}") if res.get("from") else "no data"
    head = ["| {} | Times seen | Reached 50c | Won at settle | Avg buy price (min 5) | "
            "Net/contract, hold | Net/contract, sell at 50c |", "|---|---|---|---|---|---|---|"]
    out = ["## 4. Pattern test: cheap side creeping up in the first 5 minutes", "",
           f"{res['windows']} past windows across {res['coins']} coins ({span}), from Kalshi's 1-minute history. "
           f"Updated {res['generated']}.", "",
           "A side counts if it was at or below 25c during minutes 1-5 and still under 50c at minute 5. "
           "The buy is 10 contracts at the minute-5 ask, fees included.", ""]
    out += [head[0].format("Group"), head[1], *(_row(LABELS[g], res["overall"][g]) for g in GROUPS), ""]
    out += ["Your pattern by coin:", "", head[0].format("Coin"), head[1]]
    out += [_row(c.removeprefix("KX").removesuffix("15M"), g["wobbly_rise"]) for c, g in res["per_coin"].items()]
    out += ["", "Read it like this: the pattern is real only if 'Reached 50c' and 'Won at settle' are clearly higher "
            "than the comparison row, and the net per contract is positive by more than about 2 SE. "
            "The avg buy price is roughly what the market already expected the win rate to be.", ""]
    if "late" in res:
        out += _late_markdown(res["late"])
    return out


LATE_LABELS = {"trend_1m": "Trending over the last 1 min", "trend_3m": "Trending over the last 3 min",
               "leader": "Whichever side is ahead (comparison)"}


def _net(s: dict) -> str:
    return f"{s['pnl_c']:+.2f}c (SE {s['pnl_c_se']:.2f})" if s.get("n") else ""


def _late_markdown(late: dict) -> list[str]:
    out = ["## 5. Late trend: at about 2:30 left, buy whichever side is trending", "",
           "Kalshi's history is 1-minute candles, so 2:30 left is bracketed by buying at 3:00 left and at 2:00 left. "
           "10 contracts at the ask, held to the end, fees included.", "",
           "| Rule | Time left | Times | Won | Avg buy price | Net/contract |", "|---|---|---|---|---|---|"]
    for r in LATE_RULES:
        for e in LATE_ENTRIES:
            s = late["overall"][f"{r}@{e}"]
            if not s.get("n"):
                out.append(f"| {LATE_LABELS[r]} | {e} | 0 | | | |")
                continue
            out.append(f"| {LATE_LABELS[r]} | {e} | {s['n']} | {s['won']:.1%} | {s['avg_ask'] * 100:.1f}c | {_net(s)} |")
    out += ["", "3-minute trend by coin:", "",
            "| Coin | Times | Won (3:00 left) | Net at 3:00 left | Net at 2:00 left |", "|---|---|---|---|---|"]
    for c, g in late["per_coin"].items():
        a, b = g["trend_3m@3:00"], g["trend_3m@2:00"]
        won = f"{a['won']:.1%}" if a.get("n") else ""
        out.append(f"| {c.removeprefix('KX').removesuffix('15M')} | {a.get('n', 0)} | {won} | {_net(a)} | {_net(b)} |")
    out += ["", "Winning often is not enough: late in a window the trending side is usually expensive, so the win "
            "rate has to beat the avg buy price plus fees.", ""]
    return out


# ---- fetching -------------------------------------------------------------------------

def _ts(s: str) -> int:
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


def _get(client: Any, path: str, params: dict) -> dict:
    for attempt in range(5):
        r = client.get(REST + path, params=params)
        if r.status_code == 429:
            time.sleep(1 + attempt)
            continue
        r.raise_for_status()
        time.sleep(0.15)  # stay well under the read rate limit (the recorder and bot share it)
        return r.json()
    r.raise_for_status()
    return {}


def fetch_series(client: Any, series: str, since_ts: int, cache: Path) -> list[dict]:
    have = {w["ticker"]: w for w in load_cached(cache, 0)}
    markets, cursor = [], None
    while True:
        p: dict[str, Any] = {"series_ticker": series, "status": "settled", "limit": 1000,
                             "min_close_ts": since_ts}
        if cursor:
            p["cursor"] = cursor
        d = _get(client, "/markets", p)
        markets += d.get("markets", [])
        cursor = d.get("cursor")
        if not cursor or not d.get("markets"):
            break
    todo = sorted((m for m in markets if m["ticker"] not in have and m.get("result") in ("yes", "no")),
                  key=lambda m: m["open_time"])
    new = []
    i = 0
    while i < len(todo):
        # Cost is markets x span minutes; 25 back-to-back windows = 25 x 376 = 9400 candles.
        chunk = todo[i:i + 25]
        o, c = min(_ts(m["open_time"]) for m in chunk), max(_ts(m["close_time"]) for m in chunk)
        while len(chunk) * ((c - o) // 60 + 1) > MAX_CANDLES and len(chunk) > 1:  # gaps in the listing
            chunk = chunk[: len(chunk) // 2]
            c = max(_ts(m["close_time"]) for m in chunk)
        i += len(chunk)
        d = _get(client, "/markets/candlesticks", {"market_tickers": ",".join(m["ticker"] for m in chunk),
                                                   "start_ts": o, "end_ts": c, "period_interval": 1})
        by_t = {x["market_ticker"]: x.get("candlesticks", []) for x in d.get("markets", [])}
        for m in chunk:
            op = _ts(m["open_time"])
            mins = {}
            for cs in by_t.get(m["ticker"], []):
                k = (cs["end_period_ts"] - op) // 60
                b, a = (cs.get("yes_bid") or {}).get("close_dollars"), (cs.get("yes_ask") or {}).get("close_dollars")
                if 1 <= k <= 15 and b is not None and a is not None:
                    mins[str(k)] = [float(b), float(a)]
            new.append({"series": series, "ticker": m["ticker"], "open_ts": op, "close_ts": _ts(m["close_time"]),
                        "result": m["result"], "mins": mins})
    cache.parent.mkdir(parents=True, exist_ok=True)
    with cache.open("a") as f:
        for w in new:
            f.write(json.dumps(w) + "\n")
    all_w = list(have.values()) + new
    return [w for w in all_w if w["close_ts"] >= since_ts]


def load_cached(cache: Path, since_ts: int) -> list[dict]:
    if not cache.exists():
        return []
    ws = {}
    for line in cache.read_text().splitlines():
        w = json.loads(line)
        ws[w["ticker"]] = w
    return [w for w in ws.values() if w["close_ts"] >= since_ts]


def run(days: int, out_dir: Path, series: tuple[str, ...] = SERIES, offline: bool = False) -> dict:
    import httpx

    since = int(time.time()) - days * 86400
    windows: list[dict] = []
    with httpx.Client(timeout=30) as client:
        for s in series:
            cache = out_dir / "candles" / f"{s}.jsonl"
            ws = load_cached(cache, since) if offline else fetch_series(client, s, since, cache)
            print(f"{s}: {len(ws)} windows", flush=True)
            windows += ws
    res = summarize(windows)
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = out_dir / "trend_study.json.tmp"
    tmp.write_text(json.dumps(res, indent=1))
    tmp.replace(out_dir / "trend_study.json")
    return res


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--out", default="data/research")
    ap.add_argument("--offline", action="store_true", help="recompute from the local cache, no downloads")
    a = ap.parse_args()
    res = run(a.days, Path(a.out), offline=a.offline)
    print("\n".join(to_markdown(res)))


if __name__ == "__main__":
    main()
