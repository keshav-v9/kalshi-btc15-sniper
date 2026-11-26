"""Kalshi taker fee, exact.

fee per order = ceil(coeff * C * P * (1 - P)) to the rounding unit, in dollars,
where C = contracts and P = price in dollars. Rounding is per order, so always
trade in lots. KXBTC15M reports ``fee_type: quadratic`` and ``fee_multiplier: 1``
(GET /series/KXBTC15M), i.e. coeff = 0.07 with no maker fee.

The default rounding unit is $0.01 (the spec's whole-cent ceil, and the rule for
non-direct members). Direct members are rounded to $0.0001 per Kalshi's fee
rounding docs; set ``fees.rounding_usd: 0.0001`` if that applies. Using $0.01 is
conservative: it never under-estimates the fee.
"""

from __future__ import annotations

from decimal import Decimal

from sniper.units import CC_PER_CONTRACT, PP_PER_DOLLAR, dec_ceil

DEFAULT_COEFF = Decimal("0.07")
DEFAULT_ROUNDING = Decimal("0.01")


def raw_fee(count_cc: int, price_pp: int, coeff: Decimal = DEFAULT_COEFF) -> Decimal:
    """Unrounded fee in dollars."""
    c = Decimal(count_cc) / CC_PER_CONTRACT
    p = Decimal(price_pp) / PP_PER_DOLLAR
    return coeff * c * p * (1 - p)


def order_fee(
    count_cc: int,
    price_pp: int,
    coeff: Decimal = DEFAULT_COEFF,
    rounding: Decimal = DEFAULT_ROUNDING,
) -> Decimal:
    """Fee in dollars for one order of ``count_cc`` at ``price_pp``, rounded up per order."""
    if count_cc <= 0:
        return Decimal(0)
    return dec_ceil(raw_fee(count_cc, price_pp, coeff), rounding)


def fee_per_contract(
    count_cc: int,
    price_pp: int,
    coeff: Decimal = DEFAULT_COEFF,
    rounding: Decimal = DEFAULT_ROUNDING,
) -> float:
    """Per-contract fee in dollars for a lot of this size."""
    if count_cc <= 0:
        return 0.0
    return float(order_fee(count_cc, price_pp, coeff, rounding) / (Decimal(count_cc) / CC_PER_CONTRACT))


def fee_mismatch(
    reported_usd: Decimal,
    count_cc: int,
    price_pp: int,
    coeff: Decimal = DEFAULT_COEFF,
    tolerance: Decimal = DEFAULT_ROUNDING,
) -> bool:
    """True if an exchange-reported fee is outside [raw, raw + tolerance].

    Kalshi charges trade fee plus rounding fee minus rebates, so a reported fee can
    sit anywhere from the raw formula up to one rounding unit above it. Anything
    outside that band means the fee schedule (or our formula) changed.
    """
    raw = raw_fee(count_cc, price_pp, coeff)
    lo = raw - Decimal("0.000001")
    return not (lo <= reported_usd <= raw + tolerance)
