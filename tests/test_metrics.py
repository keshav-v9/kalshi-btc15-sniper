import numpy as np
import pytest

from backtest.metrics import (
    bootstrap_ci,
    clustered_mean,
    longest_losing_streak,
    max_drawdown,
    permutation_test,
)
from sniper.model.calibrate import Isotonic, Platt, brier, log_loss, reliability


def test_clustered_mean_is_ratio_estimator():
    pnl = np.array([1.0, -19.0, 1.0, 1.0])
    n = np.array([20.0, 20.0, 20.0, 20.0])
    m, se = clustered_mean(pnl, n)
    assert m == pytest.approx(-16 / 80)
    assert se > 0


def test_bootstrap_ci_brackets_mean_and_is_seeded():
    rng = np.random.default_rng(3)
    pnl = rng.normal(0.2, 1, 300)
    n = np.full(300, 10.0)
    lo, hi = bootstrap_ci(pnl, n)
    assert lo < pnl.sum() / n.sum() < hi
    assert (lo, hi) == bootstrap_ci(pnl, n)


def test_drawdown_and_streak():
    seq = np.array([1, -2, -3, 4, -1, -1, -1])
    assert max_drawdown(seq) == 5
    assert longest_losing_streak(seq) == 3


def test_permutation_detects_real_selection_and_rejects_noise():
    rng = np.random.default_rng(0)
    edges = rng.normal(0, 0.03, 400)
    good = [{"edge": e, "pnl_pc": e + rng.normal(0, 0.01)} for e in edges]
    assert permutation_test(good, 0.02)["p_value"] < 0.01
    noise = [{"edge": e, "pnl_pc": rng.normal(0, 0.05)} for e in edges]
    assert permutation_test(noise, 0.02)["p_value"] > 0.05


def test_scores_and_calibrators():
    y = np.array([1, 0, 1, 1])
    assert brier(np.array([1, 0, 1, 1]), y) == 0
    assert log_loss(np.array([0.5] * 4), y) == pytest.approx(np.log(2))
    rel = reliability(np.array([0.1, 0.15, 0.9, 0.95]), np.array([0, 0, 1, 1]), n_bins=2)
    assert rel == [(0.125, 0.0, 2), (0.925, 1.0, 2)]
    rng = np.random.default_rng(1)
    p = rng.uniform(0, 1, 4000)
    yy = (rng.uniform(0, 1, 4000) < p**2).astype(float)  # model overconfident
    iso = Isotonic.fit(p, yy)
    assert iso.predict(0.5) == pytest.approx(0.25, abs=0.06)
    pl = Platt.fit(p, yy)
    assert 0 < pl.predict(0.5) < 0.5
