from dataclasses import replace

import pytest

from sniper.book.orderbook import OrderBook
from sniper.config import Config, Entry, Sizing
from sniper.model.fair_value import FairValue
from sniper.strategy.sniper import (
    MarketInfo,
    StrategyInputs,
    decide,
    edge,
    kelly_contracts_cc,
    price_cap,
)
from sniper.units import PriceGrid

S = 1_000_000_000
CLOSE = 2_000_000_000
GRID = PriceGrid.from_market([
    {"start": "0.0000", "end": "0.1000", "step": "0.0010"},
    {"start": "0.1000", "end": "0.9000", "step": "0.0100"},
    {"start": "0.9000", "end": "1.0000", "step": "0.0010"},
])
CFG = Config()


def book(yes_ask_pp=9400, yes_bid_pp=9350, qty=5000, ts=CLOSE * S - 40 * S):
    b = OrderBook("T")
    b.apply_snapshot([(yes_bid_pp, qty)], [(10_000 - yes_ask_pp, qty), (10_000 - yes_ask_pp - 100, qty)], ts)
    return b


def fv(p_up=0.98, z=2.5, mu=100.5, sd=0.2):
    return FairValue(mu=mu, sd=sd, sd_model=sd, p_up=p_up, z=z, k=20, m=40)


def inputs(**kw):
    base = dict(now_ns=CLOSE * S - 40 * S, market=MarketInfo("T", CLOSE - 900, CLOSE, 100.0, GRID), book=book(),
                fv=fv(), sigma=1.0, live_venues=5, blackout=None, bankroll_usd=10_000.0, already_acted=False)
    base.update(kw)
    return StrategyInputs(**base)


def test_all_rules_pass_buys_yes():
    d = decide(inputs(), CFG)
    assert d.intent is not None, d.reasons
    assert d.intent.outcome == "yes" and d.intent.count_cc == 2000
    assert d.intent.price_cap_pp >= 9400
    # 20-lot at 94c: fee ceil(0.07*20*.94*.06 = 0.07896) = $0.08 -> 0.4c/contract
    assert d.intent.edge_at_ask == pytest.approx(0.98 - 0.94 - 0.004, abs=1e-9)


@pytest.mark.parametrize("override,reason", [
    (dict(now_ns=CLOSE * S - 120 * S), "outside_time_window"),
    (dict(now_ns=CLOSE * S - 10 * S), "outside_time_window"),
    (dict(fv=None), "model_not_ready"),
    (dict(live_venues=2), "too_few_live_venues"),
    (dict(blackout="macro:CPI"), "blackout:macro:CPI"),
    (dict(already_acted=True), "already_acted_this_window"),
])
def test_gating_rules(override, reason):
    d = decide(inputs(**override), CFG)
    assert d.intent is None and reason in d.reasons


def test_stale_book_blocks():
    d = decide(inputs(book=book(ts=CLOSE * S - 45 * S)), CFG)  # 5 s old > 1 s
    assert d.intent is None and "book_stale" in d.reasons


@pytest.mark.parametrize("book_kw,fv_kw,reason", [
    (dict(yes_ask_pp=9800, yes_bid_pp=9790), {}, "yes:ask_outside_band"),
    (dict(yes_ask_pp=8000, yes_bid_pp=7990), dict(p_up=0.81), "yes:ask_outside_band"),
    ({}, dict(p_up=0.955), "yes:edge_below_min"),
    ({}, dict(z=0.5), "yes:z_below_min"),
    (dict(yes_ask_pp=9400, yes_bid_pp=9000), {}, "yes:spread_too_wide"),
])
def test_entry_rules_table(book_kw, fv_kw, reason):
    d = decide(inputs(book=book(**book_kw), fv=fv(**fv_kw)), CFG)
    assert d.intent is None
    assert reason in d.reasons


def test_buys_no_when_model_says_down():
    b = OrderBook("T")
    # NO ask 0.93 (= 1 - best YES bid 0.07), YES ask 0.075
    b.apply_snapshot([(700, 5000)], [(9250, 5000)], CLOSE * S - 40 * S)
    d = decide(inputs(book=b, fv=fv(p_up=0.02, z=-2.5, mu=99.5)), CFG)
    assert d.intent is not None, d.reasons
    assert d.intent.outcome == "no" and d.intent.best_ask_pp == 9300


def test_side_must_agree_with_model_mean():
    d = decide(inputs(fv=fv(mu=99.0)), CFG)  # p says up but mean below strike: inconsistent, skip
    assert d.intent is None and "yes:side_against_model_mean" in d.reasons


def test_price_cap_is_highest_level_with_min_edge():
    b = OrderBook("T")
    b.apply_snapshot([(9300, 100)], [(600, 100), (550, 100), (500, 100), (400, 100)], 0)  # asks .94 .945 .95 .96
    cap = price_cap(b, "yes", 0.975, 2000, GRID, CFG)
    # edges: .94 -> .0325, .945 -> .0277, .95 -> .0227, .96 -> .0127 (< 2c)
    assert cap == 9500


def test_depth_limits_size():
    d = decide(inputs(book=book(qty=700)), CFG)
    assert d.intent is not None and d.intent.count_cc == 1400  # two ask levels of 7 contracts within cap


def test_kelly_sizing():
    cfg = replace(CFG, sizing=Sizing(fixed_contracts=None))
    assert kelly_contracts_cc(0.98, 9400, 1000, 0.25) == pytest.approx(int(0.25 * (0.04 / 0.06) * 1000 / 0.94 * 100), abs=1)
    d = decide(inputs(bankroll_usd=1000.0, book=book(qty=50_000)), cfg)
    assert d.intent is not None and d.intent.count_cc == 17700  # 177 whole contracts
    shallow = decide(inputs(bankroll_usd=1000.0), cfg)
    assert shallow.intent.count_cc == 10000  # capped by 2 x 50 contracts of depth within the cap


def test_edge_includes_fee_at_lot_size():
    assert edge(0.98, 9400, 2000, CFG) == pytest.approx(0.98 - 0.94 - 0.004)
    assert edge(0.98, 9400, 100, CFG) == pytest.approx(0.98 - 0.94 - 0.01)  # 1-lot pays a full cent


def test_thresholds_come_from_config():
    strict = replace(CFG, entry=Entry(min_edge_cents=5.0))
    assert decide(inputs(), strict).intent is None
