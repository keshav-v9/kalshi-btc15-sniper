import math

import numpy as np
import pytest

from sniper.index.proxy import IndexPrint
from sniper.model.vol import VolEstimator


def feed(est, prices, t0=1_000_000_000):
    for i, p in enumerate(prices):
        est.update(IndexPrint(t0 + i, float(p), 3, 0.0))
    return t0 + len(prices) - 1


def test_recovers_known_vol():
    rng = np.random.default_rng(0)
    per_s = 0.0001  # log-return vol per second
    prices = 60000 * np.exp(np.cumsum(rng.normal(0, per_s, 4 * 3600)))
    est = VolEstimator(min_per_s_usd=0)
    feed(est, prices)
    assert est.warm
    assert est.ret_vol_per_s() == pytest.approx(per_s, rel=0.2)
    assert est.sigma_usd(0, 60000) == pytest.approx(per_s * 60000, rel=0.2)


def test_jump_guard_inflates_for_two_minutes():
    rng = np.random.default_rng(1)
    prices = list(60000 * np.exp(np.cumsum(rng.normal(0, 0.0001, 3600))))
    est = VolEstimator(min_per_s_usd=0)
    t = feed(est, prices)
    base = est.sigma_usd(t, prices[-1])
    # a 1% move inside one 5 s return
    jump = [prices[-1]] * 4 + [prices[-1] * 1.01] * 10
    t = feed(est, jump, t0=t + 1)
    assert est.in_jump_guard(t)
    assert est.sigma_usd(t, prices[-1]) > base * 1.4
    assert not est.in_jump_guard(t + 121)


def test_floor_and_absolute_minimum():
    est = VolEstimator(min_per_s_usd=2.0)
    feed(est, [60000.0] * 1200)  # dead flat market
    assert est.sigma_usd(0, 60000) == 2.0


def test_not_ready_without_data():
    assert VolEstimator().sigma_usd(0, 1.0) is None
    assert math.isfinite(0.0)
