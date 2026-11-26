Pull yesterday's report and flag anomalies.

1. Run `uv run python -m sniper.ops.report --date <yesterday UTC>`.
2. Flag: proxy match below 99% on non-borderline windows; proxy error sd rising; fill rate below 70% of the backtest; net cents/contract outside the backtest 90% band; ack latency p99 above 500 ms; any kill-switch or fee-mismatch events in the ledger `events` table.
3. Recommend actions from docs/runbook.md. Do not change config or thresholds.
