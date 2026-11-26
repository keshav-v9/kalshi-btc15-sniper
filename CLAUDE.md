# Kalshi BTC 15-min settlement sniper

## What this is
Trades KXBTC15M only in the last 15-90 s of each window, buying 85-97c
favorites when a settlement-aware model shows >= 2c edge after fees.
Full spec: docs/spec.md (read its "API reality check" section first: the live API
differs from the original PDF in several money-relevant ways).

## Hard rules
- Never read, print, log or commit secrets (.env, *.pem, *.key). Keys come from env only.
- Default ENV=demo. Never change prod config or run against prod unless I say so explicitly.
- Strategy, model and risk code must be pure and deterministic: no wall-clock
  calls; use clock.py. Live, paper and backtest share the same code path (src/sniper/engine.py).
- The risk guard can never be bypassed or disabled by strategy code.
- Fees: ceil(0.07*C*P*(1-P)) dollars per order. Tested in tests/test_fees.py.
- Kalshi book is bids-only: YES ask = 1 - best NO bid. Prices are fixed-point dollars
  (deci-cent ticks above 90c) and counts are fractional: use sniper.units (pp / cc integers).
- Orders go through V2 `POST /portfolio/events/orders`; never resend a create (client_order_id
  does not dedupe closed IOC orders). Look the order up instead.
- Never edit config/frozen_v1.yaml or docs/preregistration.md.
- Every change ships with tests. Run `uv run pytest -q` and `uv run ruff check`
  before saying a task is done.

## Commits
- Small commits, imperative messages.
- Do NOT add Co-Authored-By or "Generated with Claude Code" lines.

## Commands
- uv run pytest -q
- scripts/recorders.sh start|stop|status   (Kalshi recorded from prod, read-only)
- scripts/paper.sh start|stop|status|score (paper bot on prod data; never sends orders)
- uv run python -m recorder.record_kalshi
- uv run python -m recorder.record_spot --venue coinbase
- uv run python -m recorder.to_parquet --date 2026-12-01
- uv run python backtest/run_backtest.py --config config/default.yaml --from 2026-12-01 --to 2026-12-14
- uv run python -m sniper.ops.report --date 2026-12-01
