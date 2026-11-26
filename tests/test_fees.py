from decimal import Decimal

import pytest

from sniper.fees import fee_mismatch, fee_per_contract, order_fee, raw_fee
from sniper.units import parse_price


# The spec's fee table: 100-lot taker fee per contract and break-even win rate.
@pytest.mark.parametrize(
    "price,fee_cents,breakeven",
    [("0.50", 1.75, 0.5175), ("0.70", 1.47, 0.7147), ("0.90", 0.63, 0.9063), ("0.95", 0.34, 0.9534)],
)
def test_spec_fee_table(price, fee_cents, breakeven):
    pp = parse_price(price)
    per = fee_per_contract(10_000, pp)  # 100 contracts
    assert per * 100 == pytest.approx(fee_cents)
    assert float(price) + per == pytest.approx(breakeven)


def test_one_contract_at_50c_pays_full_2c():
    assert order_fee(100, 5000) == Decimal("0.02")


def test_rounding_is_per_order_and_up():
    # 0.07 * 20 * .95 * .05 = 0.0665 -> 0.07
    assert order_fee(2000, 9500) == Decimal("0.07")
    assert raw_fee(2000, 9500) == Decimal("0.066500")


def test_direct_member_rounding_unit():
    assert order_fee(2000, 9500, rounding=Decimal("0.0001")) == Decimal("0.0665")


def test_fractional_and_deci_cent_prices():
    # 12.5 contracts at 96.5c: 0.07*12.5*.965*.035 = 0.029553125 -> 0.03
    assert order_fee(1250, 9650) == Decimal("0.03")


def test_zero_count_zero_fee():
    assert order_fee(0, 9500) == 0


def test_fee_mismatch_band():
    assert not fee_mismatch(Decimal("0.07"), 2000, 9500)
    assert not fee_mismatch(Decimal("0.0665"), 2000, 9500)
    assert fee_mismatch(Decimal("0.20"), 2000, 9500)
    assert fee_mismatch(Decimal("0.01"), 2000, 9500)
