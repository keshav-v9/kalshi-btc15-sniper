import pytest

from sniper.feeds.spot import ADAPTERS
from tests.conftest import FIX, load_jsonl


@pytest.mark.parametrize("venue", sorted(ADAPTERS))
def test_real_fixture_parses(venue):
    ad = ADAPTERS[venue]()
    tobs = []
    for i, msg in enumerate(load_jsonl(FIX / "spot" / f"{venue}.jsonl")):
        tobs += ad.parse(msg, recv_ns=i)
    assert tobs, f"no top-of-book parsed from real {venue} messages"
    for t in tobs:
        assert t.venue == venue
        assert 1_000 < t.bid <= t.ask < 1_000_000
        assert t.ask - t.bid < 100
        assert t.src_ts_ms is None or t.src_ts_ms > 1_700_000_000_000


def test_subscription_acks_are_ignored():
    assert ADAPTERS["coinbase"]().parse({"type": "subscriptions"}, 0) == []
    assert ADAPTERS["kraken"]().parse({"channel": "status", "data": []}, 0) == []
    assert ADAPTERS["bitstamp"]().parse({"event": "bts:subscription_succeeded"}, 0) == []


def test_gemini_needs_both_sides():
    g = ADAPTERS["gemini"]()
    one = {"type": "update", "events": [{"type": "change", "side": "bid", "price": "100", "remaining": "1"}]}
    assert g.parse(one, 0) == []
    two = {"type": "update", "timestampms": 5,
           "events": [{"type": "change", "side": "ask", "price": "101", "remaining": "2"}]}
    (t,) = g.parse(two, 1)
    assert (t.bid, t.ask, t.mid) == (100.0, 101.0, 100.5)
    g.reset()
    assert g.parse(two, 2) == []


def test_cryptocom_heartbeat_reply():
    r = ADAPTERS["cryptocom"]().reply({"id": 42, "method": "public/heartbeat"})
    assert r == {"id": 42, "method": "public/respond-heartbeat"}


def test_crossed_quotes_rejected():
    m = {"type": "ticker", "product_id": "BTC-USD", "best_bid": "101", "best_bid_size": "1",
         "best_ask": "100", "best_ask_size": "1", "time": "2026-11-25T23:12:47.682631Z"}
    assert ADAPTERS["coinbase"]().parse(m, 0) == []
