#!/usr/bin/env bash
# Paper trading on the real (prod) market: read-only, simulated fills, no orders.
# Prices off Kalshi's real BRTI feed by default (INDEX_SOURCE=proxy to use the rebuilt index).
#   scripts/paper.sh start | stop | status | score | study [days]
# Results: data/paper/ledger.sqlite; scorecard: data/reports/scorecard.md; log: data/logs/paper.log
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p data/logs data/paper
# A manual stop leaves data/.stopped-paper, so scripts/autostart.sh won't restart it.
case "${1:-status}" in
  start)
    rm -f data/.stopped-paper
    if ! pgrep -f "sniper.app --mode paper" >/dev/null; then
      ENV=prod MODE=paper INDEX_SOURCE="${INDEX_SOURCE:-kalshi_brti}" LEDGER_PATH=data/paper/ledger.sqlite \
        nohup uv run python -m sniper.app --mode paper --bankroll 500 </dev/null >>data/logs/paper.log 2>&1 &
    fi
    sleep 3; "$0" status ;;
  stop)
    touch data/.stopped-paper
    pkill -INT -f "sniper.app --mode paper" || true
    for _ in $(seq 1 20); do pgrep -f "sniper.app --mode paper" >/dev/null || break; sleep 0.5; done
    "$0" status ;;
  status)
    pgrep -fl "sniper.app --mode paper" | grep -v uv || echo "paper bot not running" ;;
  score)
    uv run python -m sniper.ops.scorecard --ledger data/paper/ledger.sqlite ;;
  study)
    # Pattern test on Kalshi's public price history (read-only); only new windows are downloaded.
    uv run python -m sniper.research.trend_study --days "${2:-60}" | tail -n 3
    "$0" score >/dev/null; echo "scorecard updated" ;;
esac
