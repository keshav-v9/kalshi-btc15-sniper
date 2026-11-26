"""Backtest metrics with honest statistics.

* Net cents per contract with a window-clustered standard error (ratio
  estimator; one window = one observation).
* 90% bootstrap CI over windows (seeded, so runs are reproducible).
* Permutation test: shuffle the model's edge across eligible windows and
  re-select with the same threshold. If shuffled selections do as well, the
  "edge" is just the price band.
* P&L by seconds-left bucket and price band, drawdown, losing streaks,
  Brier of model vs market mid by bucket.
"""

from __future__ import annotations

import math
from collections import defaultdict

import numpy as np

from sniper.model.calibrate import score_table

PRICE_BANDS = [(85, 89), (89, 92), (92, 95), (95, 97.0001)]


def trades_from(tables: dict[str, list[dict]]) -> list[dict]:
    """One row per window with a filled position, in close order."""
    rows = [r for r in tables.get("settlements", []) if r.get("filled_cc", 0) > 0]
    return sorted(rows, key=lambda r: r["close_ts"])


def clustered_mean(pnl: np.ndarray, n: np.ndarray) -> tuple[float, float]:
    """Ratio mean sum(pnl)/sum(n) and its cluster-robust SE (clusters = windows)."""
    W = len(pnl)
    if W == 0 or n.sum() == 0:
        return float("nan"), float("nan")
    mean = pnl.sum() / n.sum()
    if W < 2:
        return float(mean), float("nan")
    e = pnl - mean * n
    var = W / (W - 1) * np.sum(e**2) / n.sum() ** 2
    return float(mean), float(math.sqrt(var))


def bootstrap_ci(pnl: np.ndarray, n: np.ndarray, level: float = 0.90, reps: int = 5000, seed: int = 0) -> tuple[float, float]:
    if len(pnl) < 2:
        return float("nan"), float("nan")
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(pnl), size=(reps, len(pnl)))
    means = pnl[idx].sum(axis=1) / np.maximum(n[idx].sum(axis=1), 1e-12)
    lo, hi = np.quantile(means, [(1 - level) / 2, 1 - (1 - level) / 2])
    return float(lo), float(hi)


def max_drawdown(pnl_seq: np.ndarray) -> float:
    if len(pnl_seq) == 0:
        return 0.0
    eq = np.cumsum(pnl_seq)
    peak = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    return float(np.max(peak - eq))


def longest_losing_streak(pnl_seq: np.ndarray) -> int:
    best = cur = 0
    for x in pnl_seq:
        cur = cur + 1 if x < 0 else 0
        best = max(best, cur)
    return best


def permutation_test(candidates: list[dict], min_edge: float, reps: int = 2000, seed: int = 0) -> dict:
    """candidates: one per window: {"edge": model edge at ask, "pnl_pc": realized P&L per contract}."""
    if len(candidates) < 5:
        return {"n_candidates": len(candidates), "p_value": float("nan")}
    edges = np.array([c["edge"] for c in candidates])
    pnl = np.array([c["pnl_pc"] for c in candidates])
    sel = edges >= min_edge
    if sel.sum() == 0:
        return {"n_candidates": len(candidates), "n_selected": 0, "p_value": float("nan")}
    actual = pnl[sel].mean()
    rng = np.random.default_rng(seed)
    hits = 0
    for _ in range(reps):
        s = rng.permutation(edges) >= min_edge
        if s.sum() and pnl[s].mean() >= actual:
            hits += 1
    return {"n_candidates": len(candidates), "n_selected": int(sel.sum()),
            "selected_cents": float(actual * 100), "unselective_cents": float(pnl.mean() * 100),
            "p_value": (hits + 1) / (reps + 1)}


def candidates_from(tables: dict[str, list[dict]], cfg) -> list[dict]:
    """First moment in each window's 15-90 s band where the favorite's ask sits in the
    price band: the unselective baseline the permutation test shuffles against."""
    results = {r["ticker"]: r["result"] for r in tables.get("settlements", [])}
    seen: set[str] = set()
    out = []
    e = cfg.entry
    for s in sorted(tables.get("model_snapshots", []), key=lambda r: (r["ticker"], r["ts"])):
        t = s["ticker"]
        if t in seen or t not in results or not (e.secs_left_min <= s["secs_left"] <= e.secs_left_max):
            continue
        for outcome, ask_key in (("yes", "yes_ask"), ("no", "no_ask")):
            ask = s.get(ask_key)
            if ask is None or not (e.price_min_cents / 100 <= ask <= e.price_max_cents / 100):
                continue
            p = s["p_up"] if outcome == "yes" else 1 - s["p_up"]
            fee = 0.07 * ask * (1 - ask)
            win = 1.0 if results[t] == outcome else 0.0
            out.append({"ticker": t, "edge": p - ask - fee, "pnl_pc": win - ask - fee})
            seen.add(t)
            break
    return out


def calibration_rows(tables: dict[str, list[dict]]) -> list[dict]:
    results = {r["ticker"]: r["result"] for r in tables.get("settlements", [])}
    rows = []
    for s in tables.get("model_snapshots", []):
        y = results.get(s["ticker"])
        if y is None:
            continue
        rows.append({"secs_left": s["secs_left"], "p_model": s["p_up"], "p_mid": s.get("mid"),
                     "p_ask": s.get("yes_ask"), "y": 1.0 if y == "yes" else 0.0})
    return rows


def summarize(tables: dict[str, list[dict]], cfg) -> dict:
    trades = trades_from(tables)
    intents = [d for d in tables.get("decisions", []) if d.get("action") == "intent" and d.get("verdict", "").startswith(("ok", "shrunk"))]
    orders = tables.get("orders", [])
    pnl = np.array([t["pnl_usd"] for t in trades], float)
    n = np.array([t["filled_cc"] / 100 for t in trades], float)
    mean, se = clustered_mean(pnl, n)
    lo, hi = bootstrap_ci(pnl, n)
    wins = [t for t in trades if t["result"] == t["outcome"]]
    out: dict = {
        "windows_seen": len(tables.get("markets", [])),
        "intents": len(intents),
        "orders": len(orders),
        "trades": len(trades),
        "fill_rate": (len(trades) / len(orders)) if orders else float("nan"),
        "avg_contracts": float(n.mean()) if len(n) else 0.0,
        "net_cents_per_contract": mean * 100,
        "se_cents": se * 100,
        "ci90_cents": (lo * 100, hi * 100),
        "total_pnl_usd": float(pnl.sum()),
        "win_rate": len(wins) / len(trades) if trades else float("nan"),
        "avg_entry_price": float(np.mean([t["avg_price_pp"] / 10_000 for t in trades])) if trades else float("nan"),
        "max_drawdown_usd": max_drawdown(pnl),
        "longest_losing_streak": longest_losing_streak(pnl),
    }
    by_bucket: dict[str, list] = defaultdict(list)
    by_band: dict[str, list] = defaultdict(list)
    for t in trades:
        sl = t.get("entry_secs_left")
        if sl is not None:
            b = int(max(sl - 1e-9, 0) // 15) * 15
            by_bucket[f"{b}-{b + 15}s"].append(t)
        price_c = t["avg_price_pp"] / 100
        for lo_b, hi_b in PRICE_BANDS:
            if lo_b <= price_c < hi_b:
                by_band[f"{lo_b}-{int(hi_b)}c"].append(t)
    def agg(ts):
        p = sum(x["pnl_usd"] for x in ts)
        c = sum(x["filled_cc"] for x in ts) / 100
        return {"trades": len(ts), "net_cents": 100 * p / c if c else float("nan")}
    out["by_secs_left"] = {k: agg(v) for k, v in sorted(by_bucket.items())}
    out["by_price_band"] = {k: agg(v) for k, v in sorted(by_band.items())}
    out["calibration"] = score_table(calibration_rows(tables))
    out["permutation"] = permutation_test(candidates_from(tables, cfg), cfg.entry.min_edge_cents / 100)
    return out


def format_summary(s: dict) -> str:
    lines = []
    for k, v in s.items():
        if isinstance(v, float):
            lines.append(f"{k:28s} {v:.4f}")
        elif isinstance(v, tuple):
            lines.append(f"{k:28s} ({v[0]:.3f}, {v[1]:.3f})")
        elif isinstance(v, list):
            lines.append(f"{k}:")
            for row in v:
                lines.append("    " + ", ".join(f"{a}={b:.4f}" if isinstance(b, float) else f"{a}={b}" for a, b in row.items()))
        elif isinstance(v, dict):
            lines.append(f"{k}:")
            for a, b in v.items():
                lines.append(f"    {a}: {b}")
        else:
            lines.append(f"{k:28s} {v}")
    return "\n".join(lines)
