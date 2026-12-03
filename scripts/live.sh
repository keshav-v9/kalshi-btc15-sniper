#!/usr/bin/env bash
# Tiny REAL-MONEY run on prod (config/live_tiny.yaml): 1 contract per trade, with the
# standard risk-guard limits (daily -6% stop, 4-loss pause, weekly -15% halt).
#   scripts/live.sh start | stop | status | report
# Ledger: data/live/ledger.sqlite; log: data/logs/live.log. Paper bot is unaffected.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p data/logs data/live
PAT="sniper.app --config config/live_tiny.yaml"
# A manual stop leaves data/.stopped-live, so scripts/autostart.sh won't restart it.
case "${1:-status}" in
  start)
    rm -f data/.stopped-live
    if ! pgrep -f "$PAT" >/dev/null; then
      ENV=prod ALLOW_PROD=1 \
        nohup uv run python -m sniper.app --config config/live_tiny.yaml --mode live --confirm-live \
        </dev/null >>data/logs/live.log 2>&1 &
    fi
    sleep 5; "$0" status ;;
  stop)
    touch data/.stopped-live
    pkill -INT -f "$PAT" || true
    for _ in $(seq 1 20); do pgrep -f "$PAT" >/dev/null || break; sleep 0.5; done
    "$0" status ;;
  status)
    pgrep -fl "$PAT" | grep -v uv || echo "live bot not running"
    tail -n 3 data/logs/live.log 2>/dev/null || true ;;
  report)
    sqlite3 -header -column data/live/ledger.sqlite \
      "SELECT datetime(close_ts,'unixepoch','localtime') AS closed, ticker, outcome AS side,
              avg_price_pp/100.0 AS price_c, fee_usd, result, printf('%+.2f', pnl_usd) AS pnl
         FROM settlements WHERE filled_cc > 0 ORDER BY close_ts;
       SELECT COUNT(*) AS trades, printf('%+.2f', COALESCE(SUM(pnl_usd),0)) AS total_pnl
         FROM settlements WHERE filled_cc > 0;
       SELECT json_extract(v,'$.killed_reason') AS stopped_because FROM kv WHERE k='risk_state';" ;;
esac
