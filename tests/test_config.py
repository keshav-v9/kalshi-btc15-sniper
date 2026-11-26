from decimal import Decimal

import pytest

from sniper.config import load_config


def test_default_config_loads_with_spec_values():
    c = load_config("config/default.yaml", env={})
    assert c.env == "demo" and c.mode == "paper"
    assert (c.entry.secs_left_min, c.entry.secs_left_max) == (15, 90)
    assert (c.entry.price_min_cents, c.entry.price_max_cents, c.entry.min_edge_cents) == (85, 97, 2.0)
    assert c.fees.taker_coeff == Decimal("0.07")
    assert c.rest_base.startswith("https://external-api.demo.kalshi.co")


def test_env_overrides_and_validation(tmp_path):
    c = load_config("config/default.yaml", env={"ENV": "prod", "MODE": "live"})
    assert c.env == "prod" and c.mode == "live"
    with pytest.raises(ValueError):
        load_config("config/default.yaml", env={"ENV": "staging"})
    bad = tmp_path / "bad.yaml"
    bad.write_text("entry:\n  secs_left_minn: 3\n")
    with pytest.raises(ValueError, match="unknown config keys"):
        load_config(bad, env={})


def test_index_source_env_override():
    assert load_config("config/default.yaml", env={"INDEX_SOURCE": "kalshi_brti"}).index.source == "kalshi_brti"
    with pytest.raises(ValueError):
        load_config("config/default.yaml", env={"INDEX_SOURCE": "binance"})
