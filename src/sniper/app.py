"""Live / paper entry point.

    uv run python -m sniper.app --mode paper            # default, demo env
    uv run python -m sniper.app --mode live --confirm-live   # real orders (demo env unless ENV=prod)

Safety rails:
* ``--mode live`` requires ``--confirm-live``; live on ``env: prod`` additionally needs ALLOW_PROD=1.
* Paper mode is read-only even on prod: it never builds the live order manager.
* Live mode with the proxy index refuses to start until ``model.proxy_delta_usd`` is
  measured (notebook 01).
* The Kalshi order-book websocket requires an API key even for paper trading.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import shutil
import signal
import time

from sniper.clients.auth import Signer
from sniper.clients.kalshi_rest import KalshiRest
from sniper.clients.kalshi_ws import KalshiWS
from sniper.clock import NS_PER_S, WallClock
from sniper.config import Config, load_config, load_dotenv
from sniper.engine import Engine, WState
from sniper.exec.order_manager import LiveOrderManager
from sniper.exec.sim_order_manager import SimOrderManager
from sniper.feeds.spot import ADAPTERS
from sniper.feeds.spot.base import run_spot_feed
from sniper.ledger.store import Ledger
from sniper.ops.alerts import Alerter, settlement_message
from sniper.ops.clockcheck import async_offset_ms
from sniper.ops.report import daily_report
from sniper.ops.scorecard import write_reports
from sniper.risk.guard import RiskGuard
from sniper.strategy.blackout import BlackoutCalendar
from sniper.units import parse_count

log = logging.getLogger("sniper.app")
LIFECYCLE = {"channels": ["market_lifecycle_v2"]}
BRTI = {"channels": ["cfbenchmarks_value"], "index_ids": ["BRTI"]}


def preflight(cfg: Config, confirm_live: bool) -> None:
    if cfg.mode == "live" and not confirm_live:
        raise SystemExit("refusing live mode without --confirm-live")
    # Paper mode never constructs the live order manager, so prod paper is read-only
    # (market data only). Real orders against prod need the explicit override.
    if cfg.env == "prod" and cfg.mode == "live" and os.environ.get("ALLOW_PROD") != "1":
        raise SystemExit("refusing live trading on env=prod without ALLOW_PROD=1")
    if cfg.mode == "live" and cfg.index.source == "proxy" and cfg.model.proxy_delta_usd is None:
        raise SystemExit("refusing live mode: model.proxy_delta_usd not measured yet (notebook 01)")


class App:
    def __init__(self, cfg: Config, bankroll: float | None) -> None:
        self.cfg = cfg
        self.clock = WallClock()
        self.ledger = Ledger(cfg.paths.ledger, cfg.mode)
        # Phone alerts (Discord/Telegram) are for real money only; paper alerts stay in the log.
        alert_env = None if cfg.mode == "live" else {}
        self.alerts = Alerter(env=alert_env, prefix=f"[{cfg.env}/{cfg.mode}] ")
        self.signer = Signer.from_env(lambda: time.time_ns() // 1_000_000)
        self.rest = KalshiRest(cfg.rest_base, self.signer, rate_per_s=cfg.kalshi.rest_rate_per_s)
        self.bankroll_arg = bankroll
        self.stop = asyncio.Event()
        self.guard: RiskGuard | None = None
        self.engine: Engine | None = None
        self.ws: KalshiWS | None = None
        self.sim = SimOrderManager(cfg.sim.latency_ms, cfg.sim.queue_share, cfg.fees.taker_coeff,
                                   cfg.fees.rounding_usd, id_prefix=f"paper-{self.clock.now_ns() // 1_000_000_000}")
        # ^ unique per run: the ledger's intents are keyed by order id, and a restart
        # reusing "paper-1" once crashed the Kalshi feed task (2026-11-26).
        self.live_om: LiveOrderManager | None = None
        self.kill_handled = False
        self.feed_seen: dict[str, int] = {}

    async def _bankroll(self) -> float:
        if self.cfg.mode == "live":
            b = await self.rest.get_balance()
            return int(b["balance"]) / 100
        saved = self.ledger.kv_get("risk_state")
        return float(saved["bankroll"]) if saved else (self.bankroll_arg or 500.0)

    async def setup(self) -> None:
        cfg = self.cfg
        bankroll = await self._bankroll()
        self.guard = RiskGuard(cfg, self.clock, bankroll)
        saved = self.ledger.kv_get("risk_state")
        if saved:
            self.guard.load_state({k: v for k, v in saved.items() if k != "bankroll" or cfg.mode == "paper"})
        self.engine = Engine(cfg, self.clock, self.guard, sink=self._sink,
                             blackouts=BlackoutCalendar.from_config(cfg.blackouts))
        self.ws = KalshiWS(cfg.ws_url, self.signer, on_message=self._on_kalshi, on_gap=self.engine.invalidate_books,
                           on_state=self.guard.on_ws_state, update_interval_ms=cfg.kalshi.ws_update_interval_ms)
        self.ws.extra_channels = [LIFECYCLE, BRTI]
        if cfg.mode == "live":
            self.ws.extra_channels.append({"channels": ["fill"]})
            self.live_om = LiveOrderManager(cfg, self.rest, self._write_ahead, self.alerts.send)
        series = await self.rest.get_series(cfg.series)
        if series.get("fee_type") != "quadratic" or float(series.get("fee_multiplier", 1)) != 1.0:
            self.alerts.send(f"FEE SCHEDULE CHANGED: {series.get('fee_type')} x{series.get('fee_multiplier')}; halting")
            self.guard.kill("fee_schedule_changed")
        self.alerts.send(f"bot start, bankroll ${bankroll:.2f}, index={cfg.index.source}")

    def _sink(self, table: str, row: dict) -> None:
        self.ledger.write(table, row)
        if table == "settlements" and row.get("filled_cc", 0) > 0:
            self.alerts.send(settlement_message(row, self.guard.total_pnl, self.guard.trades_settled))

    def _write_ahead(self, coid: str, intent) -> None:
        self.ledger.write_intent(coid, intent, self.clock.now_ns())

    def _on_kalshi(self, msg: dict, raw: bytes, recv_ns: int) -> None:
        self.engine.on_kalshi(msg, recv_ns)
        if msg.get("type") == "fill":
            b = msg.get("msg") or {}
            self.alerts.send(f"fill {b.get('market_ticker')} {b.get('outcome_side')} {b.get('count_fp')} @ "
                             f"{b.get('yes_price_dollars')} fee {b.get('fee_cost')}")
        self._dispatch()

    def _on_tob(self, tob) -> None:
        self.feed_seen[tob.venue] = tob.recv_ns
        self.engine.on_spot(tob)
        self._dispatch()

    def _dispatch(self) -> None:
        for intent, _snap in self.engine.take_intents():
            if self.cfg.mode == "paper":
                coid = self.sim.submit(intent, self.clock.now_ns())
                self._write_ahead(coid, intent)
                self.engine.bind_order(intent.ticker, coid)
            else:
                asyncio.get_running_loop().create_task(self._execute_live(intent))

    async def _execute_live(self, intent) -> None:
        r = await self.live_om.execute(intent)
        self.engine.bind_order(intent.ticker, r.client_order_id)
        self.engine.on_order_result(r)
        if r.status == "unknown":
            self.guard.kill("order_outcome_unknown")
        self.alerts.send(f"order {intent.ticker} {intent.outcome} {r.status} {r.filled_cc / 100} @ "
                         f"{r.avg_price_pp / 100:.1f}c fee {r.fee_usd} ack {r.ack_latency_ms}")

    # ---- loops ---------------------------------------------------------------------
    async def heartbeat(self) -> None:
        while not self.stop.is_set():
            now = self.clock.now_ns()
            self.engine.tick(now)
            for r in self.sim.poll(now, self.engine.books.books):
                self.engine.on_order_result(r)
                self.alerts.send(f"paper {r.ticker} {r.status} {r.filled_cc / 100} @ {r.avg_price_pp / 100:.1f}c")
            self._dispatch()
            why = self.guard.blocking_reason()
            if why and why.startswith("killed") and not self.kill_handled:
                self.kill_handled = True
                self.alerts.send(f"KILL SWITCH: {why}")
                if self.live_om:
                    await self.live_om.cancel_all()
            await asyncio.sleep(0.05)

    async def discovery(self) -> None:
        last_settled = 0.0
        while not self.stop.is_set():
            try:
                now = time.time()
                ms = (await self.rest.list_series_markets(self.cfg.series, "open")
                      + await self.rest.list_series_markets(self.cfg.series, "unopened"))
                for m in ms:
                    self.engine.on_market(m)
                live = [t for t, w in self.engine.windows.items()
                        if w.state != WState.DONE and w.info.open_ts - 90 <= now < w.info.close_ts + 5]
                await self.ws.add_book_markets(live)
                gone = [t for t in self.ws.book_tickers if t not in live]
                if gone:
                    await self.ws.remove_book_markets(gone)
                if now - last_settled > 60:
                    r = await self.rest.get_markets(series_ticker=self.cfg.series, status="settled", limit=10)
                    for m in r.get("markets", []):
                        self.engine.on_market(m)
                    last_settled = now
                    if self.cfg.mode == "live":
                        await self.reconcile()
                    if self.live_om:
                        for t, w in self.engine.windows.items():
                            if w.state == WState.DONE:
                                self.live_om.new_window(t)
                self.engine.prune(now)
            except Exception as e:  # noqa: BLE001
                log.warning("discovery failed: %s", e)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.stop.wait(), timeout=15)

    async def reconcile(self) -> None:
        """Every open Kalshi position in this series must be one the bot knows."""
        positions = await self.rest.get_positions(count_filter="position")
        for p in positions:
            t = p.get("ticker", "")
            if not t.startswith(self.cfg.series):
                continue
            pos = parse_count(p.get("position_fp", "0"))
            w = self.engine.windows.get(t)
            expected = 0
            if w and w.filled_cc:
                expected = w.filled_cc if w.outcome == "yes" else -w.filled_cc
            if pos != expected:
                self.alerts.send(f"POSITION MISMATCH {t}: kalshi {pos / 100} vs bot {expected / 100}")
                self.guard.on_unknown_position(t)

    async def health(self) -> None:
        last_report_day = None
        while not self.stop.is_set():
            off = await async_offset_ms()
            if off is not None:
                self.guard.on_clock_drift(off)
                if abs(off) > 100:
                    self.alerts.send(f"clock offset {off:.0f} ms")
            now = self.clock.now_ns()
            for v in self.cfg.index.venues:
                seen = self.feed_seen.get(v)
                if seen is None or now - seen > 10 * NS_PER_S:
                    log.warning("feed %s stale", v)
            du = shutil.disk_usage(self.cfg.paths.data_dir if os.path.isdir(self.cfg.paths.data_dir) else ".")
            if du.used / du.total > 0.8:
                self.alerts.send(f"disk {du.used / du.total:.0%} full")
            self.ledger.kv_set("risk_state", self.guard.to_state())
            self.ledger.kv_set("heartbeat", int(time.time()))  # the scorecard's "is it running?"
            # One page, written by the paper bot; it reads the live ledger for the real-trades section.
            if self.cfg.mode == "paper":
                try:
                    write_reports(self.ledger, self.cfg.mode, os.path.join(self.cfg.paths.data_dir, "reports"))
                except Exception as e:  # noqa: BLE001 - reporting must never stop the bot
                    log.warning("scorecard write failed: %s", e)
            day = time.strftime("%Y-%m-%d", time.gmtime())
            if last_report_day not in (None, day):
                self.alerts.send(daily_report(self.ledger, last_report_day, self.live_om.ack_ms if self.live_om else []))
            last_report_day = day
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.stop.wait(), timeout=60)

    def _task_died(self, task: asyncio.Task) -> None:
        """A background loop must never die silently: alert, and stop the bot.

        A dead feed loop leaves the process up but blind. Stopping makes the failure
        visible (paper.sh status shows it down) instead of producing frozen data.
        """
        if self.stop.is_set() or task.cancelled():
            return
        err = task.exception()
        log.error("background task %s died: %r", task.get_coro().__qualname__, err, exc_info=err)
        self.alerts.send(f"TASK DIED {task.get_coro().__qualname__}: {err!r}; stopping")
        self.stop.set()  # not a guard kill: that latches across restarts, and this is a crash, not a risk event

    async def run(self) -> None:
        await self.setup()
        tasks = [asyncio.create_task(self.ws.run()), asyncio.create_task(self.heartbeat()),
                 asyncio.create_task(self.discovery()), asyncio.create_task(self.health())]
        for v in self.cfg.index.venues:
            tasks.append(asyncio.create_task(run_spot_feed(ADAPTERS[v](), on_tob=self._on_tob, stop=self.stop)))
        for t in tasks:
            t.add_done_callback(self._task_died)
        await self.stop.wait()
        self.ws.stop()
        if self.live_om:
            await self.live_om.cancel_all()
        self.ledger.kv_set("risk_state", self.guard.to_state())
        self.ledger.kv_set("heartbeat", 0)  # stopped on purpose: show it at once
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.rest.aclose()
        self.alerts.send("bot stop")
        await asyncio.sleep(0.5)
        self.ledger.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config/default.yaml")
    ap.add_argument("--mode", choices=["paper", "live"])
    ap.add_argument("--confirm-live", action="store_true")
    ap.add_argument("--bankroll", type=float, default=None, help="paper bankroll (default: saved or $500)")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    load_dotenv()
    env = dict(os.environ)
    if a.mode:
        env["MODE"] = a.mode
    cfg = load_config(a.config, env=env)
    preflight(cfg, a.confirm_live)
    try:
        import uvloop  # type: ignore[import-not-found]

        uvloop.install()
    except ImportError:
        pass

    async def runner() -> None:
        app = App(cfg, a.bankroll)
        loop = asyncio.get_running_loop()
        for s in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(s, app.stop.set)
        await app.run()

    asyncio.run(runner())


if __name__ == "__main__":
    main()
