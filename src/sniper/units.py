"""Exact integer units for Kalshi prices and quantities.

Kalshi now quotes fixed-point strings: prices up to 4 decimals of a dollar
(``"0.9650"``) and quantities up to 2 decimals of a contract (``"12.50"``).
KXBTC15M uses ``tapered_deci_cent`` ticks (0.1c above 90c), so whole cents are
not enough. Internally:

* price  -> int ``pp`` = 1/10000 dollar   (0.9650 -> 9650)
* count  -> int ``cc`` = 1/100 contract   (12.50  -> 1250)
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

PP_PER_DOLLAR = 10_000
CC_PER_CONTRACT = 100


def parse_price(s: str | float | int) -> int:
    """'0.9650' -> 9650 pp. Rejects anything finer than 1/10000 dollar."""
    d = Decimal(str(s)) * PP_PER_DOLLAR
    if d != d.to_integral_value():
        raise ValueError(f"price {s!r} finer than 0.0001")
    return int(d)


def parse_count(s: str | float | int) -> int:
    """'12.50' -> 1250 cc."""
    d = Decimal(str(s)) * CC_PER_CONTRACT
    if d != d.to_integral_value():
        raise ValueError(f"count {s!r} finer than 0.01")
    return int(d)


def fmt_price(pp: int) -> str:
    return f"{Decimal(pp) / PP_PER_DOLLAR:.4f}"


def fmt_count(cc: int) -> str:
    return f"{Decimal(cc) / CC_PER_CONTRACT:.2f}"


def pp_to_dollars(pp: int) -> float:
    return pp / PP_PER_DOLLAR


def cc_to_contracts(cc: int) -> float:
    return cc / CC_PER_CONTRACT


@dataclass(frozen=True)
class PriceBand:
    start_pp: int
    end_pp: int
    step_pp: int


@dataclass(frozen=True)
class PriceGrid:
    """A market's valid price grid, from its ``price_ranges`` field."""

    bands: tuple[PriceBand, ...]

    @classmethod
    def from_market(cls, price_ranges: list[dict]) -> PriceGrid:
        return cls(
            tuple(
                PriceBand(parse_price(r["start"]), parse_price(r["end"]), parse_price(r["step"]))
                for r in price_ranges
            )
        )

    @classmethod
    def whole_cent(cls) -> PriceGrid:
        return cls((PriceBand(0, PP_PER_DOLLAR, 100),))

    def _band(self, pp: int) -> PriceBand:
        for b in self.bands:
            if b.start_pp <= pp <= b.end_pp:
                return b
        raise ValueError(f"price {pp} outside grid")

    def is_valid(self, pp: int) -> bool:
        if pp <= 0 or pp >= PP_PER_DOLLAR:
            return False
        return any(
            b.start_pp <= pp <= b.end_pp and (pp - b.start_pp) % b.step_pp == 0 for b in self.bands
        )

    def floor(self, pp: int) -> int:
        """Largest valid price <= pp (used to cap a buy price)."""
        b = self._band(pp)
        return b.start_pp + ((pp - b.start_pp) // b.step_pp) * b.step_pp

    def ceil(self, pp: int) -> int:
        b = self._band(pp)
        return b.start_pp + -((b.start_pp - pp) // b.step_pp) * b.step_pp


def dec_ceil(x: Decimal, unit: Decimal) -> Decimal:
    return (x / unit).to_integral_value(rounding=ROUND_CEILING) * unit


def dec_floor(x: Decimal, unit: Decimal) -> Decimal:
    return (x / unit).to_integral_value(rounding=ROUND_FLOOR) * unit
