import pytest
from hypothesis import given
from hypothesis import strategies as st

from sniper.units import PriceGrid, fmt_count, fmt_price, parse_count, parse_price

TAPERED = [
    {"end": "0.1000", "start": "0.0000", "step": "0.0010"},
    {"end": "0.9000", "start": "0.1000", "step": "0.0100"},
    {"end": "1.0000", "start": "0.9000", "step": "0.0010"},
]


def test_parse_format_roundtrip():
    assert parse_price("0.9650") == 9650
    assert fmt_price(9650) == "0.9650"
    assert parse_count("12.50") == 1250
    assert fmt_count(1250) == "12.50"


def test_parse_rejects_too_fine():
    with pytest.raises(ValueError):
        parse_price("0.96501")
    with pytest.raises(ValueError):
        parse_count("1.001")


def test_tapered_grid():
    g = PriceGrid.from_market(TAPERED)
    assert g.is_valid(9650) and g.is_valid(5000) and g.is_valid(10)
    assert not g.is_valid(5050) and not g.is_valid(0) and not g.is_valid(10000)
    assert g.floor(9655) == 9650
    assert g.floor(5099) == 5000
    assert g.ceil(5001) == 5100


@given(st.integers(min_value=1, max_value=9999))
def test_grid_floor_is_valid_and_below(pp):
    g = PriceGrid.from_market(TAPERED)
    f = g.floor(pp)
    assert f <= pp
    assert f == 0 or g.is_valid(f)
