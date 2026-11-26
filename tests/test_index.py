import pytest

from sniper.feeds.spot.base import TopOfBook
from sniper.index.proxy import KalshiBrtiIndex, ProxyIndex, parse_brti_message

S = 1_000_000_000


def tob(v, mid, ns):
    return TopOfBook(v, mid - 0.5, 1, mid + 0.5, 1, None, ns)


def test_median_on_whole_second_grid():
    ix = ProxyIndex(["a", "b", "c"])
    ix.advance(100 * S - 1)
    ix.on_tob(tob("a", 100.0, 99 * S + 100))
    ix.on_tob(tob("b", 100.2, 99 * S + 200))
    ix.on_tob(tob("c", 100.1, 99 * S + 300))
    (p,) = ix.advance(100 * S)
    assert (p.ts_sec, p.value, p.n_venues) == (100, 100.1, 3)
    # a tick after the boundary does not change the print for that second
    ix.on_tob(tob("a", 200.0, 100 * S + 1))
    assert ix.prints[-1].value == 100.1


def test_stale_and_outlier_venues_dropped():
    ix = ProxyIndex(["a", "b", "c", "d"], max_staleness_ms=2000, outlier_pct=0.005)
    ix.advance(10 * S - 1)
    ix.on_tob(tob("a", 100.0, 7 * S))   # stale (3 s old at t=10)
    ix.on_tob(tob("b", 100.0, 9 * S + 5))
    ix.on_tob(tob("c", 100.2, 9 * S + 6))
    ix.on_tob(tob("d", 110.0, 9 * S + 7))  # outlier
    (p,) = ix.advance(10 * S)
    assert p.n_venues == 2 and p.value == pytest.approx(100.1)
    h = {x.venue: x for x in ix.health(10 * S)}
    assert not h["a"].live and h["d"].outlier


def test_no_backfill_flood_after_long_gap():
    ix = ProxyIndex(["a"])
    ix.advance(0)
    ix.on_tob(tob("a", 1.0, 1))
    out = ix.advance(10_000 * S)
    assert len(out) <= 61


def test_brti_parse_both_shapes():
    m1 = {"type": "cfbenchmarks_value", "msg": {"index_id": "BRTI", "received_at": 1710000000123,
          "data": "{\"type\":\"value\",\"id\":\"BRTI\",\"time\":1710000000123,\"value\":\"68000.12\"}"}}
    assert parse_brti_message(m1) == (1710000000123, 68000.12)
    m2 = {"type": "cfbenchmarks_value_5hz", "msg": {"index_id": "BRTI", "value_usd": "68000.5", "source_ts_ms": 5}}
    assert parse_brti_message(m2) == (5, 68000.5)
    assert parse_brti_message({"type": "cfbenchmarks_value", "msg": {"index_id": "ETHUSD_RTI", "data": "{}"}}) is None


def test_brti_index_samples_by_source_time():
    ix = KalshiBrtiIndex()
    ix.advance(10 * S - 1)
    ix.on_message({"type": "cfbenchmarks_value_5hz", "msg": {"index_id": "BRTI", "value_usd": "1", "source_ts_ms": 9_800}},
                  9 * S + 900_000_000)
    ix.on_message({"type": "cfbenchmarks_value_5hz", "msg": {"index_id": "BRTI", "value_usd": "2", "source_ts_ms": 10_200}},
                  10 * S + 300_000_000)
    p = ix.advance(10 * S)[0]
    assert p.value == 1.0 and p.ts_sec == 10
    assert ix.live_venues(10 * S + 400_000_000) == 7
