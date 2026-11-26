from dataclasses import replace

import pytest

from sniper.clock import SimClock
from sniper.config import Config, Sizing
from sniper.risk.guard import RiskGuard
from sniper.strategy.sniper import OrderIntent

S = 1_000_000_000
T0 = 1_796_000_000 * S  # a Wednesday


def intent(count_cc=2000, cap=9500, ticker="T1"):
    return OrderIntent(ticker, "yes", count_cc, cap, cap, 0.98, 0.03, 40.0)


@pytest.fixture
def g(tmp_path):
    return RiskGuard(Config(), SimClock(T0), 10_000.0, kill_file=str(tmp_path / "KILL"))


def test_approves_within_limits(g):
    v = g.review(intent())
    assert v.reason == "ok" and v.approved.count_cc == 2000


def test_shrinks_to_two_percent_risk(tmp_path):
    g = RiskGuard(Config(), SimClock(T0), 500.0, kill_file=str(tmp_path / "KILL"))
    v = g.review(intent(2000, 9500))
    # $10 budget: 10 contracts cost $9.50 + fee 0.04 = 9.54; 11 cost 10.45+ -> 10
    assert v.reason == "shrunk:max_risk_per_window" and v.approved.count_cc == 1000


def test_rejects_oversize_order(g):
    g2 = replace(g.cfg, sizing=Sizing(max_contracts=200))
    g.cfg = g2
    assert g.review(intent(20_100)).reason == "order_size_over_max"


def test_rejects_below_one_contract(tmp_path):
    g = RiskGuard(Config(), SimClock(T0), 20.0, kill_file=str(tmp_path / "KILL"))
    assert g.review(intent()).reason == "risk_budget_below_one_contract"


def test_kill_file(g, tmp_path):
    (tmp_path / "KILL").write_text("")
    assert g.review(intent()).reason == "killed:kill_file"


def test_ws_dead_kills_after_5s(g):
    g.on_ws_state(False)
    assert g.review(intent()).reason == "ok"
    g.clock.advance(6 * S)
    assert g.review(intent()).reason == "killed:kalshi_ws_dead"


def test_too_few_venues_blocks_without_latching(g):
    g.on_live_venues(2)
    assert g.review(intent()).reason == "too_few_live_venues"
    g.on_live_venues(4)
    assert g.review(intent()).reason == "ok"


def test_clock_drift_kills(g):
    g.on_clock_drift(300)
    assert g.review(intent()).reason == "killed:clock_drift"


def test_reject_storm_kills(g):
    for _ in range(4):
        g.on_reject()
    assert g.killed_reason == "too_many_rejects"


def test_unknown_position_kills(g):
    g.on_unknown_position("TX")
    assert g.review(intent()).reason.startswith("killed:unknown_position")


def test_daily_loss_halts_until_next_utc_day(g):
    g.record_settlement("T0", -601.0)
    assert g.review(intent()).reason == "daily_loss_limit"
    g.clock.advance(86_400 * S)
    assert g.review(intent()).reason == "ok"


def test_weekly_drawdown_needs_manual_review(g):
    for i in range(3):
        g.record_settlement(f"T{i}", -520.0)
        g.clock.advance(86_400 * S)
    assert g.halted_reason == "weekly_drawdown"
    g.clock.advance(7 * 86_400 * S)
    assert g.review(intent()).reason == "halted:weekly_drawdown"
    g.clear_halt()
    assert g.review(intent()).reason == "ok"


def test_four_losses_pause_two_hours(g):
    for i in range(4):
        g.record_settlement(f"L{i}", -1.0)
    assert g.review(intent()).reason == "consecutive_loss_pause"
    g.clock.advance(7201 * S)
    assert g.review(intent()).reason == "ok"


def test_win_resets_streak(g):
    for i in range(3):
        g.record_settlement(f"L{i}", -1.0)
    g.record_settlement("W", 0.5)
    g.record_settlement("L9", -1.0)
    assert g.review(intent()).reason == "ok"


def test_one_open_position_and_two_orders_per_window(g):
    g.record_order("T1")
    g.record_order("T1")
    assert g.review(intent(ticker="T1")).reason == "max_orders_per_window"
    g.record_fill("T2")
    assert g.review(intent(ticker="T3")).reason == "max_open_positions"
    g.record_settlement("T2", 1.0)
    assert g.review(intent(ticker="T3")).reason == "ok"


def test_state_roundtrip(g, tmp_path):
    g.record_settlement("T", -2000.0)
    g2 = RiskGuard(Config(), SimClock(T0), 10_000.0, kill_file=str(tmp_path / "KILL"))
    g2.load_state(g.to_state())
    assert g2.halted_reason == "weekly_drawdown" and g2.bankroll == 8000.0
