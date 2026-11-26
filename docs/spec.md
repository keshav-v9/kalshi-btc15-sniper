# Kalshi BTC 15-Min Settlement Sniper: build spec (implementation copy)

Source: "Kalshi BTC 15-Min Settlement Sniper: Full Build Spec" (Nov 25, 2026).
This file keeps the numbers the code depends on and records where the live
API differs from the original document. When they disagree, the API wins and
the difference is listed in the API reality check below.

## API reality check (verified Nov 25 2026 against docs.kalshi.com and the demo API)

| Spec said | Reality | What the code does |
|---|---|---|
| Orders: `POST /portfolio/orders`, `side=yes/no`, price in cents | Legacy order writes return **410 Gone**. V2 `POST /portfolio/events/orders` takes `side: bid/ask` quoted on the YES leg, `price` as a dollar string, `count` as a fixed-point string, and requires `self_trade_prevention_type` | `OrderRequest.to_v2_body()`: buying NO at q is `side=ask` at YES price `1-q` |
| Prices in whole cents | KXBTC15M uses `tapered_deci_cent`: 0.1c ticks below 10c and **above 90c** (exactly the 85-97c band). Off-grid prices are rejected | Integer units of $0.0001 (`pp`); caps snapped to the market's `price_ranges` |
| Integer contracts | Counts are fixed-point strings and fills can be fractional (0.01) | Integer units of 0.01 contract (`cc`); the bot orders whole contracts |
| Duplicate orders are deduped by `client_order_id` | Only while the order is **open**. An IOC closes immediately, so a retried create can double-fill | Never resend a create; on timeout look the order up; unresolved => `unknown`, kill switch, reconcile |
| Target price: "find the field" | `floor_strike` on the market. `strike_type: greater_or_equal`, so **ties resolve YES**. Settlement average is rounded to 2 decimals | `market_info_from_api`; P(Up) = P(A >= K) |
| BRTI is licensed; rebuild it | Kalshi streams the real BRTI on authenticated websocket channels `cfbenchmarks_value` (1/s, with the running final-minute average) and `cfbenchmarks_value_5hz` | Both sources are implemented; `index.source: proxy` (spec default) or `kalshi_brti`. The recorder always captures BRTI, so proxy error can be measured directly |
| Measure delta against "implied truth" | Settled markets expose `expiration_value` (the exact settlement average) and the next window's `floor_strike` is the same kind of average | Report and notebook 01 measure delta against these exact values |
| Book: NO bids in NO prices | REST still does. The websocket is moving to YES-leg prices for NO levels (`use_yes_price`, default to flip) | WS subscribes with `use_yes_price: true` explicitly and converts |
| Hosts `api.elections.kalshi.com` / `demo-api.kalshi.co` | Still supported; recommended hosts are `external-api(.demo).kalshi.com/co` and `external-api-ws(...)` | `config.REST_BASE` / `WS_URL` |
| Keys: RSA-PSS | Ed25519 is now the default key type | `auth.py` detects the key type and signs accordingly |
| Fee schedule PDF | `GET /series/KXBTC15M` returns `fee_type: quadratic`, `fee_multiplier: 1` | App checks this at startup and kills trading if it changes. Direct members may be rounded to $0.0001 instead of $0.01 (`fees.rounding_usd`) |
| Exchange shards | KXBTC15M lives on **exchange shard 2**; collateral must be on that shard | Runbook: fund shard 2 or enable automatic rebalancing |
| Constituents | itBit/Paxos suspended from BRTI (Jul 27 2026). Bullish (Dec 2024) and Crypto.com (Mar 2025) added. LMAX has no public market-data websocket | Proxy venues: coinbase, kraken, bitstamp, gemini, bullish, cryptocom. Confirm the roster on CF Benchmarks' constituent list |
| Rate limits | Token buckets: Basic tier 200 tokens/s read; most requests cost 10 tokens; cancels cost 2 | Client-side token bucket at 8 requests/s |

Spec-internal conflict: validation lots of 10-25 contracts at 95c risk about $19-24,
but the hard per-window cap is 2% of bankroll ($4-10 on a $200-500 bankroll).
Hard limits win: the risk guard shrinks the order to fit (about 10 contracts at
$500, about 4 at $200). Raise the bankroll or accept smaller lots during Gate 5.

## Market
Each window asks whether the 60 s BRTI average before close is >= the 60 s average
before open (K). New window every 15 minutes, 24/7, except Kalshi maintenance
(Thursday 3-5 AM ET per market pages; verify with `GET /exchange/schedule`).

## Pricing model (src/sniper/model/fair_value.py)
Prints at seconds T-59..T. With k observed (mean A_bar), m = 60-k left and the next
print f seconds away:

    mu = (k*A_bar + m*S)/60
    Var(A) = sigma^2/3600 * (m^2 (f-1) + m(m+1)(2m+1)/6)

This is the spec's Phase A `sigma^2 (tau + (n+1)(2n+1)/(6n))` (= tau + 20.503 at n=60)
and Phase B `sigma^2 m(m+1)(2m+1)/(6*60^2)` in one formula, continuous across the
window start. P(Up) = F((mu-K)/sqrt(Var + delta^2)), F = normal or unit-variance
Student-t (dof 5). Monte Carlo test: closed form within 2%.

Volatility (model/vol.py): 5 s log returns; EWMA half-life 300 s; per-second =
var5/5; 70/30 blend with a 60-minute estimate; floor at the 7-day 10th percentile;
jump guard (|r5| > 5 sigma => x1.5 for 120 s and a trading blackout).

Edge: `edge_side = p_side - ask - fee(ask, lot)/contracts`.

## Entry rules (all must pass; strategy/sniper.py)
1. 15 s <= time to close <= 90 s
2. side ask in [85c, 97c]
3. edge >= 2.0c per contract after fees, at the lot size
4. |mu - K| / sd >= 1.0, and the side agrees with sign(mu - K)
5. >= 3 live proxy venues (fresh within 2 s), Kalshi book updated within 1 s, book valid
6. side spread <= 3c
7. no blackout: macro calendar +-10 min, Kalshi maintenance (incl. not holding into it), jump guard

Order: one IOC limit at the price cap (highest price with edge >= 2c). Partial
fills are kept; no chasing. Size = min(depth within cap, fixed 20 contracts during
validation or 0.25 Kelly, 2% bankroll at risk, 200 contracts). Hold to settlement.
One position per window.

## Risk (risk/guard.py)
2% bankroll at risk per window (shrink); 6% daily loss (halt to next UTC day);
15% weekly drawdown (halt, manual review); 4 consecutive losses (pause 2 h);
1 open position; 200 contracts max (reject); 2 orders per window.
Kill switches: `KILL` file; Kalshi websocket down > 5 s; < 3 live venues (blocks);
clock drift > 250 ms; > 3 rejects in 10 min; unknown position; fee schedule change;
order outcome unknown.

## Validation gates (docs/preregistration.md is written by you, not by code)
Data split over ~4 weeks: weeks 1-2 training, week 3 validation, week 4 holdout (touched once).
1. Proxy accuracy: result match >= 99% where |closing avg - K| > $5; delta measured.
2. Model beats market: out-of-sample Brier better than mid in the 90-15 s bucket.
3. Holdout backtest: frozen config, 50% queue share, measured latency: net > 0c/contract,
   bootstrap 90% lower bound > -0.5c, >= 150 trades.
4. Live paper: 2 weeks or 300 decisions; P&L within the backtest 90% band; fill rate within 70%.
5. Small live: $200-500, >= 300 fills, 90% lower bound > 0.
Re-validate from Gate 3 after any model or threshold change.
