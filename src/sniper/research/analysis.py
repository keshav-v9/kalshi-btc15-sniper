"""Helpers for the research notebooks. All analysis replays the raw recordings
through the same Engine, so research numbers match what the bot would compute."""

from __future__ import annotations

import statistics
from dataclasses import replace

import numpy as np

from backtest.replay import recorded_events, replay
from sniper.config import Config, Index


def replay_tables(cfg: Config, data_dir: str, start: str, end: str, source: str | None = None, **kw) -> dict:
    if source:
        cfg = replace(cfg, index=Index(source=source, outlier_pct=cfg.index.outlier_pct, venues=cfg.index.venues))
    ev = recorded_events(data_dir, start, end, cfg.index.venues)
    return replay(ev, cfg, **kw).tables


def proxy_accuracy(tables: dict, min_gap_usd: float = 5.0) -> dict:
    """Gate 1. Compares the index's 60 s averages with Kalshi's exact values.

    * closing: proxy avg over (T-60, T] vs ``expiration_value`` and the result
    * opening: proxy avg over (open-60, open] vs ``floor_strike`` (K)
    """
    prints = {r["ts_sec"]: r["value"] for r in tables.get("proxy_index", [])}

    def avg(end_s: int) -> float | None:
        v = [prints[s] for s in range(end_s - 59, end_s + 1) if s in prints]
        return statistics.fmean(v) if len(v) >= 55 else None

    close_err, open_err, match, n, borderline = [], [], 0, 0, 0
    markets = {m["ticker"]: m for m in tables.get("markets", [])}
    for s in tables.get("settlements", []):
        a = avg(s["close_ts"])
        if a is None:
            continue
        sv = s.get("settle_value")
        if sv not in (None, ""):
            close_err.append(a - float(sv))
        m = markets.get(s["ticker"])
        if m:
            o = avg(m["open_ts"])
            if o is not None:
                open_err.append(o - m["target_K"])
        if abs(a - s["strike"]) <= min_gap_usd:
            borderline += 1
            continue
        n += 1
        match += ("yes" if a >= s["strike"] else "no") == s["result"]
    errs = np.array(close_err + open_err)
    return {
        "compared": n, "matched": match, "match_rate": match / n if n else float("nan"), "borderline": borderline,
        "delta_usd": float(errs.std(ddof=1)) if len(errs) > 1 else float("nan"),
        "bias_usd": float(errs.mean()) if len(errs) else float("nan"),
        "close_err": close_err, "open_err": open_err,
    }


def edge_distribution(tables: dict, lo: float = 15, hi: float = 90) -> list[float]:
    """Notebook 03: model edge vs the favorite's ask across final-90 s snapshots."""
    out = []
    for s in tables.get("model_snapshots", []):
        if not (lo <= s["secs_left"] <= hi):
            continue
        for side, key in (("yes", "yes_ask"), ("no", "no_ask")):
            a = s.get(key)
            if a is None or not 0.85 <= a <= 0.97:
                continue
            p = s["p_up"] if side == "yes" else 1 - s["p_up"]
            out.append(p - a - 0.07 * a * (1 - a))
    return out
