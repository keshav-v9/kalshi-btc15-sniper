Run a backtest and summarize it.

1. Run `uv run python backtest/run_backtest.py --config config/default.yaml --from $ARGUMENTS` (arguments: `<from> --to <to>` plus optional `--latency 0,150,500 --queue 1.0,0.5,0.25`).
2. Summarize the metrics table: trades, fill rate, net cents/contract with SE and the 90% CI, win rate vs average entry price, P&L by seconds-left bucket and price band, drawdown, Brier model vs mid per bucket, and the permutation p-value.
3. State the number of trials on record and remind me that repeated tuning needs a multiple-comparisons correction. Never touch the holdout week unless I say this is the Gate 3 run.
