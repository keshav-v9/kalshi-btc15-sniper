"""Regressions from the 2026-11-26 overnight run: a silent Kalshi socket after exchange
maintenance froze the index for 12 hours, and re-listed settled markets erased paper fills."""

import asyncio
import random

import websockets

from sniper.clients.kalshi_ws import KalshiWS
from sniper.clock import NS_PER_S, SimClock
from sniper.config import Config
from sniper.engine import Engine, OrderResult, WState
from sniper.index.proxy import IndexPrint
from sniper.ledger.store import Ledger
from sniper.risk.guard import RiskGuard
from tests.synth import market

CFG = Config()


def _engine(rows=None):
    clock = SimClock(0)
    sink = (lambda t, r: rows.append((t, r))) if rows is not None else None
    return Engine(CFG, clock, RiskGuard(CFG, clock, 1000.0, kill_file="/nonexistent"), sink=sink)


def _warm(eng, until_sec):
    rng = random.Random(1)
    px = 60_000.0
    for s in range(until_sec + 1):
        px += rng.gauss(0, 10)
        p = IndexPrint(s, px, 7, 100.0)
        eng.index.prints.append(p)
        eng.vol.update(p)
    assert eng.vol.warm


def test_model_refuses_a_frozen_index():
    eng = _engine()
    _warm(eng, 1000)
    eng.on_market(market("X", 900, 1800, 60_000.0))
    w = eng.windows["X"]
    fv, _ = eng.model_for(w, int(1001.5 * NS_PER_S))
    assert fv is not None  # fresh: last print 1.5 s ago
    fv, sigma = eng.model_for(w, int(1010 * NS_PER_S))
    assert fv is None and sigma is not None  # 10 s without a print: feed is dead


def test_settled_window_is_never_settled_again_after_prune():
    rows: list = []
    eng = _engine(rows)
    eng.on_market(market("X", 0, 900, 100.0))
    w = eng.windows["X"]
    w.state, w.outcome = WState.ORDER_PENDING, "yes"
    eng.on_order_result(OrderResult("X", "paper-1", "filled", 1000, 8900))
    settled = market("X", 0, 900, 100.0)
    settled["result"] = "yes"
    eng.on_market(settled)
    eng.prune(now_s=900 + 7200)  # window dropped from memory an hour later...
    assert "X" not in eng.windows
    eng.on_market(settled)  # ...then the "recently settled" listing shows it again
    s = [r for t, r in rows if t == "settlements"]
    assert len(s) == 1 and s[0]["filled_cc"] == 1000
    assert abs(s[0]["pnl_usd"] - (10 - 8.9)) < 1e-9
    assert "X" not in eng.windows


def test_ledger_keeps_the_first_settlement(tmp_path):
    led = Ledger(tmp_path / "l.sqlite", "paper")
    row = {"ticker": "X", "result": "yes", "outcome": "yes", "filled_cc": 1000, "avg_price_pp": 8900,
           "fee_usd": "0.07", "pnl_usd": 1.03, "close_ts": 900}
    led.write("settlements", row)
    # A restarted bot re-reads the settled market with no position.
    led.write("settlements", {**row, "outcome": None, "filled_cc": 0, "avg_price_pp": 0, "fee_usd": "0",
                              "pnl_usd": 0.0})
    assert led.query("SELECT filled_cc, pnl_usd FROM settlements WHERE ticker='X'") == [(1000, 1.03)]


async def test_silent_socket_reconnects():
    connects = []

    async def mute_server(conn):
        connects.append(1)
        await conn.wait_closed()  # accept and answer pings, but never send data

    async with websockets.serve(mute_server, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        ws = KalshiWS(f"ws://127.0.0.1:{port}", None, on_message=lambda *a: None, idle_timeout_s=0.3)
        task = asyncio.create_task(ws.run())
        for _ in range(60):
            if len(connects) >= 2:
                break
            await asyncio.sleep(0.1)
        ws.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert len(connects) >= 2


async def test_handler_error_does_not_kill_the_feed():
    got = []

    async def chatty_server(conn):
        for i in range(3):
            await conn.send(f'{{"type": "ticker", "n": {i}}}')
        await conn.wait_closed()

    def on_message(msg, raw, recv_ns):
        got.append(msg["n"])
        if msg["n"] == 0:
            raise RuntimeError("bug in a handler")  # e.g. a ledger write failing

    async with websockets.serve(chatty_server, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        ws = KalshiWS(f"ws://127.0.0.1:{port}", None, on_message=on_message, idle_timeout_s=5)
        task = asyncio.create_task(ws.run())
        for _ in range(50):
            if len(got) >= 3:
                break
            await asyncio.sleep(0.05)
        ws.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert got[:3] == [0, 1, 2]


def _paper_app(tmp_path, monkeypatch, name):
    from dataclasses import replace

    from sniper import app as app_mod

    monkeypatch.setattr(app_mod.Signer, "from_env", classmethod(lambda cls, now_ms: None))
    cfg = replace(Config(), env="prod", mode="paper",
                  paths=replace(Config().paths, ledger=str(tmp_path / f"{name}.sqlite")))
    return app_mod.App(cfg, bankroll=500.0)


async def test_paper_order_ids_are_unique_across_restarts(tmp_path, monkeypatch):
    from sniper import app as app_mod

    a = _paper_app(tmp_path, monkeypatch, "a")
    later = a.clock.now_ns() + 5 * NS_PER_S
    monkeypatch.setattr(app_mod.WallClock, "now_ns", lambda self: later)
    b = _paper_app(tmp_path, monkeypatch, "b")  # the same bot, restarted later
    assert a.sim.id_prefix != b.sim.id_prefix
    for x in (a, b):
        await x.rest.aclose()
        x.ledger.close()


async def test_dead_background_task_stops_the_bot(tmp_path, monkeypatch):
    a = _paper_app(tmp_path, monkeypatch, "c")
    sent = []
    a.alerts.send = sent.append

    async def boom():
        raise RuntimeError("feed loop crashed")

    t = asyncio.create_task(boom())
    t.add_done_callback(a._task_died)
    await asyncio.gather(t, return_exceptions=True)
    await asyncio.sleep(0)
    assert a.stop.is_set() and sent and "TASK DIED" in sent[0]
    await a.rest.aclose()
    a.ledger.close()


async def test_paper_bot_never_posts_phone_alerts(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://example.invalid/hook")
    a = _paper_app(tmp_path, monkeypatch, "d")
    assert not a.alerts.configured
    await a.rest.aclose()
    a.ledger.close()


async def test_settled_trade_sends_an_alert(tmp_path, monkeypatch):
    a = _paper_app(tmp_path, monkeypatch, "e")
    a.guard = RiskGuard(a.cfg, a.clock, 50.0, kill_file="/nonexistent")
    sent = []
    a.alerts.send = sent.append
    a.guard.record_settlement("X", 0.08)
    a._sink("settlements", {"ticker": "X", "result": "yes", "outcome": "yes", "filled_cc": 100,
                            "avg_price_pp": 9100, "fee_usd": "0.01", "pnl_usd": 0.08, "close_ts": 900})
    a._sink("settlements", {"ticker": "Y", "result": "no", "outcome": None, "filled_cc": 0,
                            "avg_price_pp": 0, "fee_usd": "0", "pnl_usd": 0.0, "close_ts": 1800})
    assert sent == ["✅ WON +$0.08 on X (1 YES @ 91.0c). Total +$0.08 over 1 trade."]
    await a.rest.aclose()
    a.ledger.close()
