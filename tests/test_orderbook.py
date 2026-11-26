from hypothesis import given
from hypothesis import strategies as st

from sniper.book.orderbook import OrderBook
from sniper.clients.kalshi_ws import KalshiBookHandler, SeqTracker


def test_derived_asks_and_depth():
    b = OrderBook("T")
    b.apply_snapshot(yes=[(9400, 1000), (9300, 500)], no=[(400, 2000), (300, 700)], ts_ns=1)
    assert b.best_ask("yes") == (9600, 2000)  # 1 - best NO bid
    assert b.best_ask("no") == (600, 1000)
    assert b.spread("yes") == 200
    assert b.depth_up_to("yes", 9600) == 2000
    assert b.depth_up_to("yes", 9700) == 2700
    assert b.mid() == 0.95


def test_delta_and_invalidation():
    b = OrderBook("T")
    b.apply_delta("yes", 9000, 100, 1)  # ignored: no snapshot yet
    assert b.best_bid("yes") is None
    b.apply_snapshot([(9000, 100)], [], 2)
    b.apply_delta("yes", 9000, -100, 3)
    assert b.best_bid("yes") is None
    b.apply_delta("yes", 9000, -1, 4)  # would go negative -> invalidate
    assert not b.valid


@given(
    st.lists(st.tuples(st.sampled_from(["yes", "no"]), st.integers(100, 9900), st.integers(1, 10_000)), max_size=60)
)
def test_adding_then_removing_returns_to_snapshot(ops):
    b = OrderBook("T")
    b.apply_snapshot([(5000, 300)], [(4000, 200)], 0)
    for side, p, q in ops:
        b.apply_delta(side, p, q, 1)
    for side, p, q in reversed(ops):
        b.apply_delta(side, p, -q, 2)
    assert b.valid
    assert b.yes_bids == {5000: 300} and b.no_bids == {4000: 200}


@given(st.dictionaries(st.integers(1, 9999), st.integers(1, 10**6), max_size=30),
       st.dictionaries(st.integers(1, 9999), st.integers(1, 10**6), max_size=30))
def test_ask_levels_sorted_and_consistent(yes, no):
    b = OrderBook("T")
    b.apply_snapshot(list(yes.items()), list(no.items()), 0)
    lv = b.ask_levels("yes")
    assert lv == sorted(lv)
    if no:
        assert lv[0][0] == 10_000 - max(no)
        assert b.depth_up_to("yes", 10_000) == sum(no.values())


def test_ws_handler_converts_yes_leg_no_prices():
    h = KalshiBookHandler(use_yes_price=True)
    h.handle(
        {"type": "orderbook_snapshot", "sid": 1, "seq": 1,
         "msg": {"market_ticker": "T", "yes_dollars_fp": [["0.9400", "10.00"]], "no_dollars_fp": [["0.9600", "5.50"]]}},
        recv_ns=1,
    )
    b = h.books["T"]
    # NO level reported at yes-leg 0.96 = a NO bid at 0.04, so YES ask = 0.96
    assert b.no_bids == {400: 550}
    assert b.best_ask("yes") == (9600, 550)
    h.handle({"type": "orderbook_delta", "sid": 1, "seq": 2,
              "msg": {"market_ticker": "T", "price_dollars": "0.9650", "delta_fp": "3.00", "side": "no"}}, recv_ns=2)
    # NO bid at 0.035 is worse than the 0.04 bid, so the YES ask stays 0.96
    assert b.best_ask("yes") == (9600, 550)
    h.handle({"type": "orderbook_delta", "sid": 1, "seq": 3,
              "msg": {"market_ticker": "T", "price_dollars": "0.9550", "delta_fp": "2.00", "side": "no"}}, recv_ns=3)
    assert b.best_ask("yes") == (9550, 200)
    assert b.ask_levels("yes") == [(9550, 200), (9600, 550), (9650, 300)]


def test_rest_snapshot_uses_no_prices():
    h = KalshiBookHandler()
    h.apply_rest_snapshot("T", {"orderbook_fp": {"yes_dollars": [["0.9910", "20.00"]], "no_dollars": [["0.0050", "1.00"]]}}, 5)
    assert h.books["T"].best_ask("yes") == (9950, 100)


def test_seq_tracker_detects_gap():
    s = SeqTracker()
    assert s.check(1, 5) and s.check(1, 6)
    assert not s.check(1, 8)
    assert s.check(2, 1)


async def test_ok_replies_on_book_sid_are_not_gaps():
    from sniper.clients.kalshi_ws import KalshiWS

    gaps = []
    ws = KalshiWS("wss://x", None, on_message=lambda *a: None, on_gap=lambda: gaps.append(1))
    msgs = [
        {"type": "subscribed", "msg": {"channel": "orderbook_delta", "sid": 3}},
        {"type": "orderbook_snapshot", "sid": 3, "seq": 1, "msg": {}},
        {"type": "orderbook_delta", "sid": 3, "seq": 2, "msg": {}},
        {"type": "ok", "sid": 3, "seq": 3, "msg": {"market_tickers": ["NEW"]}},  # add_markets reply
        {"type": "orderbook_snapshot", "sid": 3, "seq": 4, "msg": {}},
        {"type": "orderbook_delta", "sid": 3, "seq": 5, "msg": {}},
    ]
    for m in msgs:
        await ws._track(m)
    assert gaps == []
    await ws._track({"type": "orderbook_delta", "sid": 3, "seq": 7, "msg": {}})  # a real gap
    assert gaps == [1]
