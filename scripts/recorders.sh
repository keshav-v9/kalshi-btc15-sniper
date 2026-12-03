#!/usr/bin/env bash
# Start/stop all recorders locally (laptop use; on a VM use systemd instead).
#   scripts/recorders.sh start | stop | status
# Logs: data/logs/*.log. Recording stops when the Mac sleeps or goes offline.
set -euo pipefail
cd "$(dirname "$0")/.."
VENUES="coinbase kraken bitstamp gemini bullish cryptocom"
mkdir -p data/logs
# A manual stop leaves data/.stopped-recorders, so scripts/autostart.sh won't restart it.
case "${1:-status}" in
  start)
    rm -f data/.stopped-recorders
    for v in $VENUES; do
      if ! pgrep -f "recorder.record_spot --venue $v" >/dev/null; then
        nohup uv run python -m recorder.record_spot --venue "$v" </dev/null >>"data/logs/spot-$v.log" 2>&1 &
      fi
    done
    # Kalshi market data is recorded from prod (read-only: the recorder never places orders;
    # approved 2026-11-25). The bot's own env comes from config/.env and defaults to demo.
    if ! pgrep -f "recorder.record_kalshi" >/dev/null; then
      ENV="${RECORD_ENV:-prod}" nohup uv run python -m recorder.record_kalshi </dev/null >>data/logs/kalshi.log 2>&1 &
    fi
    sleep 3; "$0" status ;;
  stop)
    touch data/.stopped-recorders
    pkill -INT -f "recorder.record_" || true
    for _ in $(seq 1 20); do pgrep -f "recorder.record_" >/dev/null || break; sleep 0.5; done
    pkill -TERM -f "recorder.record_" 2>/dev/null || true  # anything still alive after 10 s
    "$0" status ;;
  status)
    pgrep -fl "recorder.record_" | grep -v uv || echo "no recorders running" ;;
esac
