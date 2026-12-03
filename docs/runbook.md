# Runbook

## Running it
| What | Command |
|---|---|
| Record Kalshi (needs API key for books/BRTI; REST snapshots without) | `uv run python -m recorder.record_kalshi` |
| Record one spot venue (one process per venue) | `uv run python -m recorder.record_spot --venue coinbase` |
| All recorders (Kalshi from prod, read-only) | `scripts/recorders.sh start / stop / status` |
| Paper bot on the real market (read-only, simulated fills) | `scripts/paper.sh start / stop / status` |
| Paper scorecard (saved to data/reports/scorecard.md) | `scripts/paper.sh score` |
| Pattern test on all 15-min coins' history (scorecard section 4) | `scripts/paper.sh study [days]` |
| Live bot (demo env) | `uv run python -m sniper.app --mode live --confirm-live` |
| Nightly Parquet | `uv run python -m recorder.to_parquet --date YYYY-MM-DD` |
| Daily report | `uv run python -m sniper.ops.report --date YYYY-MM-DD` |
| Backtest | `uv run python backtest/run_backtest.py --from A --to B --latency 0,150,500 --queue 1.0,0.5,0.25` |

On a laptop, recording only runs while it is awake and online. Sleep and Wi-Fi
drops leave gaps; the replay treats gaps as truth (no backfill beyond 60 s), and
gappy windows will fail the proxy-accuracy check. For continuous data, deploy to a
VM with `deploy/setup_vm.sh`.

## Before any live money (things only you do)
1. Create a dedicated Kalshi API key for the bot (Ed25519 default is fine). Store the
   private key by hand, `chmod 600`; set KALSHI_KEY_ID / KALSHI_KEY_PATH in `.env` (mode 600).
2. KXBTC15M is on **exchange shard 2**: fund that shard (or enable automatic
   rebalancing), or orders fail with `insufficient_balance`.
3. Measure `model.proxy_delta_usd` (notebook 01) and fill `config/macro_calendar.csv`.
4. Write and commit `config/frozen_v1.yaml` and `docs/preregistration.md` (template:
   `docs/preregistration.template.md`) before Gate 3.
5. Flip `ENV=prod` and `ALLOW_PROD=1` yourself, and fund the account. Never deposit more mid-test.

## Situations
| Situation | Do this |
|---|---|
| Alert: kill switch fired | Check logs and the ledger `events` table for the reason. Confirm no open orders on Kalshi's site. Fix, delete the `KILL` file if present, clear the latched kill (restart clears an in-memory kill; persisted state is in ledger `kv.risk_state`, set `killed_reason` to null), then restart in paper mode for 1 hour first |
| Order outcome unknown | Check Kalshi fills/positions for the client_order_id in the ledger `intents` table. Reconciliation runs every minute; the bot stays killed until you clear it |
| Position mismatch | Never trade through it. Compare `/portfolio/positions` with ledger `settlements` and `orders`; close or account for the stray position by hand |
| Kalshi maintenance window | The bot stops entering 60 s before and during it. Verify it resumed afterwards |
| Fee mismatch / fee schedule changed | Stop live trading. Re-read the fee schedule and `GET /series/KXBTC15M` (`fee_type`, `fee_multiplier`); update `fees.*` and re-validate from Gate 3 |
| Proxy match rate drops | Check whether a venue's API changed (parser fixtures in tests/fixtures/spot) or CF changed constituents |
| Weekly drawdown halt | Manual review. Then clear with `RiskGuard.clear_halt()` (set `halted_reason` null in `kv.risk_state`) |
| Losing streak within limits | Do nothing. Variance is expected; trust the pre-registered rules |
| Clock offset alert | `chronyc tracking`; on macOS `sntp -sS time.apple.com` |

## Deploys
Tag every live version (`git tag v1.0.x`). Each deploy goes paper -> live, never
straight to live. Keep the previous tag ready to roll back.

## Keeping secrets out of git (the repo is public)
Keys live only in `.env` and outside the repo (`*.key`, `*.pem`); both are git-ignored.
A pre-commit hook (`scripts/check_secrets.py`) refuses commits containing private keys,
Discord/Telegram tokens, webhook URLs, key IDs, personal emails or home-folder paths, and
any `.env`, key, ledger or `data/` file. Enable it once per clone:
`git config core.hooksPath .githooks`. Scan everything: `python3 scripts/check_secrets.py --all`.
