from decimal import Decimal

import httpx
import pytest

from sniper.book.orderbook import OrderBook
from sniper.clients.kalshi_rest import KalshiAPIError, KalshiRest, OrderRequest
from sniper.config import Config
from sniper.exec.order_manager import LiveOrderManager
from sniper.exec.sim_order_manager import SimOrderManager
from sniper.strategy.sniper import OrderIntent

S = 1_000_000_000


def intent(outcome="yes", count=2000, cap=9500):
    return OrderIntent("T", outcome, count, cap, 9400, 0.98, 0.03, 40.0)


def test_v2_order_body_yes_and_no():
    y = OrderRequest("T", "yes", 2000, 9450, "c1").to_v2_body()
    assert (y["side"], y["price"], y["count"], y["time_in_force"]) == ("bid", "0.9450", "20.00", "immediate_or_cancel")
    n = OrderRequest("T", "no", 1000, 9300, "c2").to_v2_body()
    assert (n["side"], n["price"]) == ("ask", "0.0700")  # buy NO at .93 == sell YES at .07
    with pytest.raises(ValueError):
        OrderRequest("T", "yes", 100, 10_000, "c3").to_v2_body()


def test_sim_fills_after_latency_against_later_book():
    om = SimOrderManager(150, 0.5, Decimal("0.07"), Decimal("0.01"))
    b = OrderBook("T")
    b.apply_snapshot([], [(600, 2000), (550, 4000)], 0)  # asks .94 x20, .945 x40
    om.submit(intent(count=2000, cap=9450), now_ns=0)
    assert om.poll(100_000_000, {"T": b}) == []
    b.apply_snapshot([], [(550, 4000)], 1)  # the .94 level vanished during latency
    (r,) = om.poll(150_000_000, {"T": b})
    assert r.status == "filled" and r.filled_cc == 2000 and r.avg_price_pp == 9450  # half of 40 = 20
    assert r.fee_usd == Decimal("0.08")  # 0.07*20*.945*.055 = 0.0727 -> 0.08


def test_sim_respects_cap_and_partial():
    om = SimOrderManager(0, 1.0, Decimal("0.07"), Decimal("0.01"))
    b = OrderBook("T")
    b.apply_snapshot([], [(600, 500), (400, 9000)], 0)  # .94 x5, .96 x90
    om.submit(intent(count=2000, cap=9500), 0)
    (r,) = om.poll(0, {"T": b})
    assert r.status == "partial" and r.filled_cc == 500 and r.avg_price_pp == 9400


def test_sim_invalid_book_unfilled():
    om = SimOrderManager(0, 1.0, Decimal("0.07"), Decimal("0.01"))
    om.submit(intent(), 0)
    (r,) = om.poll(0, {"T": OrderBook("T")})
    assert r.status == "unfilled"


class FakeRest:
    def __init__(self, create, orders=None):
        self._create, self._orders, self.creates = create, orders or [], 0

    async def create_order(self, req):
        self.creates += 1
        if isinstance(self._create, Exception):
            raise self._create
        return self._create

    async def find_order_by_client_id(self, ticker, coid):
        for o in self._orders:
            o["client_order_id"] = coid
            return o
        return None


async def test_live_ioc_fill_and_no_side_price():
    rest = FakeRest({"order_id": "o", "fill_count": "10.00", "remaining_count": "0.00",
                     "average_fill_price": "0.0650", "average_fee_paid": "0.0043", "ts_ms": 1})
    alerts = []
    om = LiveOrderManager(Config(), rest, lambda c, i: None, alerts.append)
    r = await om.execute(intent("no", 1000, 9400))
    assert r.status == "filled" and r.filled_cc == 1000 and r.avg_price_pp == 9350
    assert r.fee_usd == Decimal("0.043") and not alerts


async def test_live_never_resends_on_timeout(monkeypatch):
    cfg = Config()
    rest = FakeRest(TimeoutError(), orders=[])
    alerts = []
    om = LiveOrderManager(cfg, rest, lambda c, i: None, alerts.append)
    import asyncio
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda s: real_sleep(0))
    r = await om.execute(intent())
    assert rest.creates == 1 and r.status == "unknown" and alerts


async def test_live_lookup_recovers_fill_after_timeout(monkeypatch):
    rest = FakeRest(OSError("reset"), orders=[{"fill_count_fp": "20.00", "taker_fill_cost_dollars": "18.9000",
                                                "maker_fill_cost_dollars": "0", "taker_fees_dollars": "0.07",
                                                "maker_fees_dollars": "0"}])
    import asyncio
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda s: real_sleep(0))
    om = LiveOrderManager(Config(), rest, lambda c, i: None, lambda m: None)
    r = await om.execute(intent())
    assert rest.creates == 1 and r.status == "filled" and r.avg_price_pp == 9450


async def test_live_local_rate_limit():
    rest = FakeRest({"order_id": "o", "fill_count": "0.00", "remaining_count": "20.00", "ts_ms": 1})
    om = LiveOrderManager(Config(), rest, lambda c, i: None, lambda m: None)
    assert (await om.execute(intent())).status == "unfilled"
    assert (await om.execute(intent())).status == "unfilled"
    assert (await om.execute(intent())).error == "local_rate_limit"
    assert rest.creates == 2


async def test_rest_signs_path_without_query_and_maps_errors():
    seen = {}

    def handler(req: httpx.Request):
        seen["path"] = req.url.path
        seen["headers"] = dict(req.headers)
        return httpx.Response(409, json={"error": {"code": "order_already_exists", "message": "dup"}})

    class FakeSigner:
        def headers(self, method, path):
            seen["signed"] = (method, path)
            return {"KALSHI-ACCESS-KEY": "k"}

    rest = KalshiRest("https://x.test/trade-api/v2", FakeSigner(), transport=httpx.MockTransport(handler))
    with pytest.raises(KalshiAPIError) as e:
        await rest.get_orders(ticker="T", limit=5)
    assert e.value.code == "order_already_exists"
    assert seen["signed"] == ("GET", "/trade-api/v2/portfolio/orders")
    await rest.aclose()
