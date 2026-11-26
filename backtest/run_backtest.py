"""Run the replay backtest over recorded data and print the metrics table.

    uv run python backtest/run_backtest.py --config config/default.yaml \\
        --from 2026-12-01 --to 2026-12-14 [--latency 0,150,500] [--queue 1.0,0.5,0.25]

Every run is appended to data/backtest_trials.jsonl with its config hash, so the
number of parameter combinations tried is on record (correct for it: testing 50
variants and picking the best is how public backtests fooled themselves).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backtest.metrics import format_summary, summarize  # noqa: E402
from backtest.replay import recorded_events, replay  # noqa: E402
from sniper.config import load_config  # noqa: E402
from sniper.strategy.blackout import BlackoutCalendar  # noqa: E402


def config_hash(cfg) -> str:
    return hashlib.sha256(json.dumps(asdict(cfg), sort_keys=True, default=str).encode()).hexdigest()[:12]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config/default.yaml")
    ap.add_argument("--from", dest="start", required=True)
    ap.add_argument("--to", dest="end", required=True)
    ap.add_argument("--bankroll", type=float, default=500.0)
    ap.add_argument("--latency", default=None, help="comma list of ms, default = config sim.latency_ms")
    ap.add_argument("--queue", default=None, help="comma list of queue shares, default = config")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    cfg = load_config(a.config, env={})
    lats = [float(x) for x in a.latency.split(",")] if a.latency else [cfg.sim.latency_ms]
    queues = [float(x) for x in a.queue.split(",")] if a.queue else [cfg.sim.queue_share]
    trials = Path(cfg.paths.data_dir) / "backtest_trials.jsonl"
    trials.parent.mkdir(parents=True, exist_ok=True)
    blackouts = BlackoutCalendar.from_config(cfg.blackouts)
    for lat in lats:
        for q in queues:
            ev = recorded_events(cfg.paths.data_dir, a.start, a.end, cfg.index.venues)
            res = replay(ev, cfg, a.bankroll, latency_ms=lat, queue_share=q, blackouts=blackouts,
                         keep_tables={"markets", "decisions", "orders", "settlements", "model_snapshots"})
            s = summarize(res.tables, cfg)
            s = {"latency_ms": lat, "queue_share": q, "events": res.events, **s}
            with trials.open("a") as f:
                f.write(json.dumps({"ts": int(time.time()), "config_hash": config_hash(cfg), "from": a.start,
                                    "to": a.end, "latency_ms": lat, "queue_share": q,
                                    "net_cents": s["net_cents_per_contract"], "trades": s["trades"]}) + "\n")
            n_trials = sum(1 for _ in trials.open())
            print(json.dumps(s, default=str) if a.json else f"\n=== latency {lat} ms, queue {q} ===\n{format_summary(s)}")
            print(f"[trials on record: {n_trials}; config {config_hash(cfg)}]")


if __name__ == "__main__":
    main()
