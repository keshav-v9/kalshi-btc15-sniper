# Pre-registration (template — copy to docs/preregistration.md, fill in, commit BEFORE Gate 3)

The commit hash of docs/preregistration.md + config/frozen_v1.yaml is the proof the
goalposts did not move. Write this yourself; code never edits it.

- Date / commit of frozen config:
- Data split: training = , validation = , holdout = (touched exactly once)
- Index source (proxy | kalshi_brti) and measured delta (USD):
- Thresholds: secs_left [15, 90]; price band [85c, 97c]; min edge 2.0c; min z 1.0; max spread 3c; min venues 3
- Model: dist = ; dof = ; vol half-life = ; blend = ; calibration (none | isotonic | Platt, fitted on training only):
- Sizing during validation: fixed __ contracts (risk guard may shrink to 2% of bankroll)
- Sim: latency __ ms (measured p95), queue share 0.5
- Number of configurations tried before freezing (from data/backtest_trials.jsonl):

## Pass criteria
- Gate 1: result match >= 99% where |closing avg - K| > $5; delta = ____
- Gate 2: validation-week Brier(model) < Brier(mid) in the 90-15 s bucket
- Gate 3: holdout net > 0 c/contract AND bootstrap 90% lower bound > -0.5 c AND >= 150 trades
- Gate 4: 2 weeks / 300 decisions; live P&L within backtest 90% band; fill rate >= 70% of backtest
- Gate 5: >= 300 fills; 90% lower bound on net c/contract > 0

## Decision rule on failure
Stop or go back as the spec says. Never loosen a threshold to pass.
