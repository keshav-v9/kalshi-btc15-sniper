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


def test_ws_drop_pauses_then_resumes_by_itself(g):
    g.on_ws_state(False)
    assert g.review(intent()).reason == "kalshi_ws_down"  # blocks at once
    g.clock.advance(3600 * S)  # a long outage still never latches a kill
    assert g.review(intent()).reason == "kalshi_ws_down" and g.killed_reason is None
    g.on_ws_state(True)
    assert g.review(intent()).reason == "kalshi_ws_recovering"  # books re-snapshot first
    g.clock.advance(59 * S)
    assert g.review(intent()).reason == "kalshi_ws_recovering"
    g.clock.advance(2 * S)
    assert g.review(intent()).reason == "ok"


def test_ws_flap_restarts_the_wait(g):
    g.on_ws_state(False)
    g.on_ws_state(True)
    g.clock.advance(50 * S)
    g.on_ws_state(False)
    g.on_ws_state(True)  # dropped again: the 60 s wait starts over
    g.clock.advance(30 * S)
    assert g.review(intent()).reason == "kalshi_ws_recovering"
    g.clock.advance(31 * S)
    assert g.review(intent()).reason == "ok"


def test_ws_drop_does_not_hide_a_kill(g, tmp_path):
    g.on_ws_state(False)
    (tmp_path / "KILL").write_text("")
    assert g.review(intent()).reason == "killed:kill_file"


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


def _tiny(tmp_path, bankroll=48.0, stop_after=4):
    from sniper.config import load_config

    cfg = load_config("config/live_tiny.yaml", env={})
    cfg = replace(cfg, risk=replace(cfg.risk, stop_if_negative_after_trades=stop_after))
    return cfg, RiskGuard(cfg, SimClock(T0), bankroll, kill_file=str(tmp_path / "KILL"))


def test_live_tiny_config_is_small_and_on_prod():
    from sniper.config import load_config

    cfg = load_config("config/live_tiny.yaml", env={})
    assert (cfg.env, cfg.mode, cfg.index.source) == ("prod", "live", "kalshi_brti")
    assert cfg.sizing.fixed_contracts == 4 and cfg.sizing.max_contracts == 4
    assert cfg.risk.stop_if_negative_after_trades is None  # owner chose the standard limits
    assert cfg.paths.ledger == "data/live/ledger.sqlite"


def test_live_tiny_fits_four_contracts_at_97c_but_never_five(tmp_path):
    _, g = _tiny(tmp_path, bankroll=48.0)
    v = g.review(intent(400, 9700))
    assert v.reason == "ok" and v.approved.count_cc == 400
    assert g.review(intent(500, 9700)).reason == "order_size_over_max"
    g.bankroll = 40.0  # after losses the budget shrinks: 4 @ 97c no longer fits, so it buys 3
    v = g.review(intent(400, 9700))
    assert v.reason == "shrunk:max_risk_per_window" and v.approved.count_cc == 300


def test_live_tiny_daily_stop_after_two_four_contract_losses(tmp_path):
    _, g = _tiny(tmp_path, bankroll=48.0, stop_after=None)
    g.record_settlement("A", -3.42)  # 4 @ 85c + fee
    assert g.review(intent(400, 9000)).reason == "ok"
    g.record_settlement("B", -3.42)
    assert g.review(intent(400, 9000)).reason == "daily_loss_limit"


def test_live_tiny_weekly_halt_after_about_three_net_losses(tmp_path):
    _, g = _tiny(tmp_path, bankroll=48.0, stop_after=None)
    g.record_settlement("A", -3.55)  # 4 @ 88c + fee
    g.record_settlement("B", -3.55)
    assert g.halted_reason is None  # two losses: only the daily stop
    g.record_settlement("C", -3.55)  # -$10.65 >= 22% of $48 ($10.56)
    assert g.halted_reason == "weekly_drawdown"


def test_stop_rule_waits_for_four_trades(tmp_path):
    _, g = _tiny(tmp_path)
    g.record_settlement("A", -0.92)  # an early loss alone does not stop it...
    assert g.killed_reason is None and g.trades_settled == 1
    g.record_settlement("B", 0.05)
    g.record_settlement("C", 0.05)
    g.record_settlement("D", 0.05)  # ...but still negative at trade 4 does, for good
    assert g.killed_reason == "negative_after_4_trades"
    assert g.review(intent(100, 9000)).reason == "killed:negative_after_4_trades"
    g.record_settlement("E", 5.0)  # a later win does not un-kill it
    assert g.killed_reason == "negative_after_4_trades"


def test_stop_rule_fires_on_first_negative_after_four(tmp_path):
    _, g = _tiny(tmp_path)
    for t in "ABCD":
        g.record_settlement(t, 0.08)
    assert g.killed_reason is None  # +$0.32 after 4
    g.record_settlement("E", -0.92)  # -$0.60 total at trade 5
    assert g.killed_reason == "negative_after_5_trades"


def test_stop_rule_survives_restart(tmp_path):
    _, g = _tiny(tmp_path)
    for t in "ABC":
        g.record_settlement(t, -0.3)
    saved = g.to_state()
    _, g2 = _tiny(tmp_path, bankroll=47.0)  # live restart re-reads the balance
    g2.load_state({k: v for k, v in saved.items() if k != "bankroll"})
    assert g2.trades_settled == 3 and abs(g2.total_pnl + 0.9) < 1e-9
    g2.record_settlement("D", 0.1)
    assert g2.killed_reason == "negative_after_4_trades"


def test_stop_rule_off_by_default(g):
    for t in "ABCDEF":
        g.record_settlement(t, -1.0)
    assert g.killed_reason is None




def test_restart_clears_a_retired_ws_kill_but_no_other(tmp_path):
    for reason, expected in (("kalshi_ws_dead", None), ("too_many_rejects", "too_many_rejects"),
                             ("kill_file", "kill_file"), ("order_outcome_unknown", "order_outcome_unknown")):
        g = RiskGuard(Config(), SimClock(T0), 100.0, kill_file=str(tmp_path / "KILL"))
        g.load_state({"killed_reason": reason})
        assert g.killed_reason == expected
