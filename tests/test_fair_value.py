import math

import numpy as np
import pytest

from sniper.model.fair_value import (
    WindowState,
    closing_variance,
    fair_value,
    naive_close_sd,
    window_state,
)

T = 1_000_000_020  # close at a whole second


def test_phase_a_matches_spec_tau_plus_20_5():
    ws = window_state(now_s=T - 60 - 100, close_ts=T, observed=[])
    assert ws.k == 0 and ws.m == 60
    # spec: sigma^2 (tau + (n+1)(2n+1)/(6n)); the "20.5" is that term rounded (20.5028)
    assert closing_variance(ws, 1.0) == pytest.approx(100 + 61 * 121 / 360)
    assert closing_variance(ws, 1.0) == pytest.approx(120.5, abs=0.01)


def test_phase_b_matches_spec_formula():
    for m in (1, 10, 30, 59):
        ws = WindowState(k=60 - m, m=m, a_bar=1.0, f=1.0)
        assert closing_variance(ws, 2.0) == pytest.approx(4.0 * m * (m + 1) * (2 * m + 1) / (6 * 3600))


def test_spec_quoted_sds():
    # 30 s left: ~1.6 sigma vs naive 5.5 sigma; 10 s left: ~0.33 sigma
    ws30 = window_state(T - 30, T, [100.0] * 30)
    ws10 = window_state(T - 10, T, [100.0] * 50)
    assert math.sqrt(closing_variance(ws30, 1)) == pytest.approx(1.62, abs=0.01)
    assert naive_close_sd(30, 1) == pytest.approx(5.48, abs=0.01)
    assert math.sqrt(closing_variance(ws10, 1)) == pytest.approx(0.33, abs=0.01)


def test_window_state_counts():
    ws = window_state(T - 30.4, T, [1.0] * 29)
    assert (ws.k, ws.m) == (29, 31)
    assert ws.f == pytest.approx(0.4)
    assert window_state(T + 5, T, [1.0] * 60).m == 0


def test_continuity_at_window_start():
    before = closing_variance(window_state(T - 60.0001, T, []), 1)
    after = closing_variance(window_state(T - 59.9999, T, []), 1)
    assert before == pytest.approx(after, abs=1e-3)


@pytest.mark.parametrize("now", [T - 200.0, T - 75.5, T - 45.25, T - 12.0, T - 0.5])
def test_monte_carlo_matches_closed_form_within_2pct(now):
    rng = np.random.default_rng(7)
    sigma, n = 3.0, 200_000
    ws = window_state(now, T, [0.0] * 60)
    # simulate a 1 s random walk from `now`; prints at the remaining whole seconds
    offsets = np.array([ws.f + j for j in range(ws.m)])
    steps = np.diff(np.concatenate([[0.0], offsets]))
    paths = np.cumsum(rng.standard_normal((n, ws.m)) * sigma * np.sqrt(steps), axis=1)
    avg = (ws.k * 0.0 + paths.sum(axis=1)) / 60
    assert avg.var() == pytest.approx(closing_variance(ws, sigma), rel=0.02)


def test_probability_and_delta_humility():
    ws = window_state(T - 20, T, [100.0] * 40)
    fv = fair_value(ws, spot=100.0, strike=99.0, sigma=0.5, delta=0.0)
    # sd = 0.5 * sqrt(20*21*41/6/3600) = 0.4464 -> z = 2.24 -> p = 0.9875
    assert fv.mu == 100.0 and fv.p_up == pytest.approx(0.98745, abs=1e-4)
    humble = fair_value(ws, spot=100.0, strike=99.0, sigma=0.5, delta=5.0)
    assert 0.5 < humble.p_up < fv.p_up
    at_strike = fair_value(window_state(T - 20, T, [99.0] * 40), spot=99.0, strike=99.0, sigma=0.5, delta=0.0)
    assert at_strike.p_up == pytest.approx(0.5) and at_strike.z == 0
    # locked-in prints matter: spot at the strike but 40 prints at 100 already observed
    locked = fair_value(ws, spot=99.0, strike=99.0, sigma=0.5, delta=0.0)
    assert locked.mu == pytest.approx((40 * 100 + 20 * 99) / 60) and locked.p_up > 0.9


def test_student_t_fatter_tails():
    ws = window_state(T - 60, T, [])
    n = fair_value(ws, 100.0, 97.0, 0.2, 0.0, "normal")
    t = fair_value(ws, 100.0, 97.0, 0.2, 0.0, "student_t", 5)
    assert t.p_up < n.p_up  # more mass far from the mean at high z


def test_settled_window_is_deterministic():
    ws = window_state(T + 1, T, [100.0] * 60)
    assert fair_value(ws, 50.0, 99.0, 1.0, 0.0).p_up == 1.0
