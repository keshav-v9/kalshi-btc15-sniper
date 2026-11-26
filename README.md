# kalshi-btc15-sniper

A research-first trading system for Kalshi's 15-minute Bitcoin markets (KXBTC15M).
It trades only in the last 15-90 s of a window, buying 85-97c favorites when a
settlement-aware model (the closing price is a 60-print average, partly locked in
during the final minute) says the ask is underpriced by >= 2c after fees.

The system is built to find out cheaply whether that edge exists: record data,
calibrate, backtest on a pre-registered holdout, paper trade, then small live size.

- Spec and API deviations: [docs/spec.md](docs/spec.md)
- Operating it: [docs/runbook.md](docs/runbook.md)
- Rules for contributors (and Claude Code): [CLAUDE.md](CLAUDE.md)

```
uv sync
uv run pytest -q
uv run python -m recorder.record_spot --venue coinbase   # start recording first
uv run python -m sniper.app --mode paper                  # needs a Kalshi API key (demo)
```

Layout: `src/sniper` (clients, feeds, index, book, model, strategy, risk, exec,
ledger, ops, engine), `recorder/`, `backtest/`, `notebooks/`, `deploy/`, `tests/`.
Live, paper and backtest share one decision path (`src/sniper/engine.py`).
