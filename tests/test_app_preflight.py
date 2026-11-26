from dataclasses import replace

import pytest

from sniper.app import preflight
from sniper.config import Config, Model


def test_live_requires_confirmation():
    with pytest.raises(SystemExit, match="confirm-live"):
        preflight(replace(Config(), mode="live"), confirm_live=False)


def test_prod_live_requires_allow_prod(monkeypatch):
    monkeypatch.delenv("ALLOW_PROD", raising=False)
    cfg = replace(Config(), env="prod", mode="live", model=Model(proxy_delta_usd=3.0))
    with pytest.raises(SystemExit, match="ALLOW_PROD"):
        preflight(cfg, confirm_live=True)
    monkeypatch.setenv("ALLOW_PROD", "1")
    preflight(cfg, confirm_live=True)


def test_prod_paper_is_read_only_and_allowed(monkeypatch):
    monkeypatch.delenv("ALLOW_PROD", raising=False)
    preflight(replace(Config(), env="prod", mode="paper"), confirm_live=False)


async def test_paper_mode_never_builds_live_order_manager(tmp_path, monkeypatch):
    from sniper import app as app_mod

    class DummySigner:
        def headers(self, method, path):
            raise AssertionError("paper setup must not sign any request")

    async def get_series(self, series):
        return {"fee_type": "quadratic", "fee_multiplier": 1}

    async def get_balance(self):
        return {"balance": 50_000}

    monkeypatch.setattr(app_mod.Signer, "from_env", classmethod(lambda cls, now_ms: DummySigner()))
    monkeypatch.setattr(app_mod.KalshiRest, "get_series", get_series)
    monkeypatch.setattr(app_mod.KalshiRest, "get_balance", get_balance)
    for mode, expect_live in (("paper", False), ("live", True)):
        cfg = replace(Config(), env="prod", mode=mode, paths=replace(Config().paths, ledger=str(tmp_path / f"{mode}.sqlite")))
        a = app_mod.App(cfg, bankroll=500.0)
        await a.setup()
        assert (a.live_om is not None) is expect_live
        await a.rest.aclose()
        a.ledger.close()
