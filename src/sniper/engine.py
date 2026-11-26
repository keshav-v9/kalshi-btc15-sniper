"""The single decision path shared by live, paper and backtest.

Drivers (``app.py`` live/paper, ``backtest/replay.py``) push events into the
Engine and execute the intents it emits through an order manager. The Engine
never does I/O and reads time only from the injected clock, so a replay of the
same events produces byte-identical decisions.

Per-window state machine: DISCOVERED -> WATCH -> ARMED -> ORDER_PENDING ->
POSITIONED | FLAT -> SETTLING -> DONE.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sniper.clients.kalshi_ws import KalshiBookHandler
from sniper.clock import NS_PER_S, Clock
from sniper.config import Config
from sniper.feeds.spot.base import TopOfBook
from sniper.index.proxy import IndexPrint, KalshiBrtiIndex, ProxyIndex
from sniper.model.fair_value import fair_value, window_state
from sniper.model.vol import VolEstimator
from sniper.risk.guard import RiskGuard
from sniper.strategy.blackout import BlackoutCalendar
from sniper.strategy.sniper import Decision, MarketInfo, OrderIntent, StrategyInputs, decide
from sniper.units import PP_PER_DOLLAR, PriceGrid

log = logging.getLogger(__name__)


class WState(StrEnum):
    DISCOVERED = "DISCOVERED"
    WATCH = "WATCH"
    ARMED = "ARMED"
    ORDER_PENDING = "ORDER_PENDING"
    POSITIONED = "POSITIONED"
    FLAT = "FLAT"
    SETTLING = "SETTLING"
    DONE = "DONE"


@dataclass
class OrderResult:
    ticker: str
    client_order_id: str
    status: str  # filled | partial | unfilled | rejected | unknown
    filled_cc: int = 0
    avg_price_pp: int = 0
    fee_usd: Decimal = Decimal(0)
    reported_fee: bool = False
    ack_latency_ms: float | None = None
    error: str | None = None


@dataclass
class Window:
    info: MarketInfo
    state: WState = WState.DISCOVERED
    outcome: str | None = None
    filled_cc: int = 0
    avg_price_pp: int = 0
    fee_usd: Decimal = Decimal(0)
    client_order_id: str | None = None
    decision_snapshot: dict = field(default_factory=dict)
    last_snapshot_sec: int = -1
    result: str | None = None
    pnl_usd: float | None = None


def parse_ts(s: str) -> int:
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


def market_info_from_api(m: dict[str, Any]) -> MarketInfo | None:
    """Kalshi market object -> MarketInfo. Needs ``floor_strike`` (the target K)."""
    if m.get("floor_strike") is None or m.get("strike_type") not in (None, "greater_or_equal"):
        return None
    grid = PriceGrid.from_market(m["price_ranges"]) if m.get("price_ranges") else PriceGrid.whole_cent()
    return MarketInfo(
        ticker=m["ticker"],
        open_ts=parse_ts(m["open_time"]),
        close_ts=parse_ts(m["close_time"]),
        strike=float(m["floor_strike"]),
        grid=grid,
    )


Sink = Callable[[str, dict], None]  # (table, row) -> None; ledger or backtest collector


class Engine:
    def __init__(
        self,
        cfg: Config,
        clock: Clock,
        guard: RiskGuard,
        sink: Sink | None = None,
        blackouts: BlackoutCalendar | None = None,
        snapshot_every_s: int = 1,
    ) -> None:
        self.cfg = cfg
        self.clock = clock
        self.guard = guard
        self.sink = sink or (lambda table, row: None)
        self.blackouts = blackouts or BlackoutCalendar([], cfg.blackouts.maintenance_weekday,
                                                       cfg.blackouts.maintenance_start, cfg.blackouts.maintenance_end)
        self.books = KalshiBookHandler(use_yes_price=True)
        self.proxy = ProxyIndex(cfg.index.venues, cfg.entry.max_feed_staleness_ms, cfg.index.outlier_pct)
        self.brti = KalshiBrtiIndex(cfg.entry.max_feed_staleness_ms)
        self.index = self.brti if cfg.index.source == "kalshi_brti" else self.proxy
        self.vol = VolEstimator.from_config(cfg.model)
        self.windows: dict[str, Window] = {}
        # Settled tickers outlive prune(), so a later "recently settled" listing cannot
        # resurrect a window and settle it again with no position.
        self.settled: set[str] = set()
        # Prints are once per second for the previous second; allow the feed's own
        # staleness budget plus that lag before calling the index dead.
        self.max_index_age_s = cfg.entry.max_feed_staleness_ms / 1000 + 2
        self.snapshot_every_s = snapshot_every_s
        self.pending_intents: list[tuple[OrderIntent, dict]] = []
        d = cfg.model.proxy_delta_usd
        self.delta = d if d is not None else cfg.model.proxy_delta_default_usd
        if cfg.index.source == "kalshi_brti" and d is None:
            self.delta = 0.01  # settlement rounding only

    # ---- event inputs ---------------------------------------------------------------
    def _advance_index(self, now_ns: int) -> None:
        for p in self.index.advance(now_ns):
            self._on_print(p)
        other = self.proxy if self.index is self.brti else self.brti
        for p in other.advance(now_ns):
            self.sink("index_alt", {"ts_sec": p.ts_sec, "value": p.value, "source": type(other).__name__})

    def on_market(self, m: dict[str, Any]) -> None:
        """A Kalshi market object (REST discovery or recorded dump)."""
        t = m.get("ticker")
        if not t or t in self.settled:
            return
        w = self.windows.get(t)
        if w is None or (w.state in (WState.DISCOVERED, WState.WATCH) and m.get("floor_strike") is not None
                         and float(m["floor_strike"]) != w.info.strike):
            # Upcoming markets are listed with "Target price: TBD"; K can arrive or change
            # until the window is underway, so refresh it rather than freezing the first value.
            info = market_info_from_api(m)
            if info is None:
                return
            if w is None:
                self.windows[t] = Window(info)
            else:
                w.info = info
            self.sink("markets", {"ticker": t, "open_ts": info.open_ts, "close_ts": info.close_ts,
                                  "target_K": info.strike})
        res = m.get("result")
        if res in ("yes", "no"):
            self.on_settlement(t, res, m.get("expiration_value"))

    def on_spot(self, tob: TopOfBook) -> None:
        self._advance_index(tob.recv_ns)
        self.proxy.on_tob(tob)
        self._evaluate(tob.recv_ns)

    def on_kalshi(self, msg: dict[str, Any], recv_ns: int) -> None:
        self._advance_index(recv_ns)
        typ = msg.get("type")
        if typ == "rest_market":  # recorder's REST market snapshot
            self.on_market(msg.get("msg") or {})
        elif typ in ("cfbenchmarks_value", "cfbenchmarks_value_5hz"):
            self.brti.on_message(msg, recv_ns)
        elif typ in ("orderbook_snapshot", "orderbook_delta"):
            self.books.handle(msg, recv_ns)
        elif typ == "market_lifecycle_v2":
            body = msg.get("msg") or {}
            if body.get("result") in ("yes", "no"):
                self.on_settlement(body["market_ticker"], body["result"], body.get("settlement_value"))
        self._evaluate(recv_ns)

    def on_rest_book(self, ticker: str, resp: dict, recv_ns: int) -> None:
        self.books.apply_rest_snapshot(ticker, resp, recv_ns)

    def invalidate_books(self) -> None:
        self.books.invalidate_all()

    def tick(self, now_ns: int) -> None:
        """Periodic heartbeat so prints, snapshots and state advance without data."""
        self._advance_index(now_ns)
        self._evaluate(now_ns)

    # ---- internals --------------------------------------------------------------------
    def _on_print(self, p: IndexPrint) -> None:
        self.vol.update(p)
        self.sink("proxy_index", {"ts_sec": p.ts_sec, "value": p.value, "n_venues": p.n_venues,
                                  "max_staleness_ms": round(p.max_staleness_ms, 1)})

    def model_for(self, w: Window, now_ns: int):
        last = self.index.last
        now_s = now_ns / NS_PER_S
        sigma = self.vol.sigma_usd(now_s, last.value if last else None)
        if last is None or sigma is None or not self.vol.warm:
            return None, sigma
        if now_s - last.ts_sec > self.max_index_age_s:
            return None, sigma  # index stopped printing: never price off a frozen value
        T = w.info.close_ts
        observed = [p.value for p in self.index.prints_between(T - 59, min(T, int(now_s)))]
        ws = window_state(now_s, T, observed)
        fv = fair_value(ws, last.value, w.info.strike, sigma, self.delta, self.cfg.model.dist, self.cfg.model.t_dof)
        return fv, sigma

    def _blackout(self, now_s: float, secs_left: float) -> str | None:
        r = self.blackouts.reason(now_s, hold_s=max(0.0, secs_left))
        if r:
            return r
        if self.vol.in_jump_guard(now_s):
            return "jump_guard"
        return None

    def _evaluate(self, now_ns: int) -> None:
        now_s = now_ns / NS_PER_S
        sec = int(now_s)
        e = self.cfg.entry
        live_venues = self.index.live_venues(now_ns)
        self.guard.on_live_venues(live_venues)
        for w in self.windows.values():
            if w.state in (WState.DONE, WState.SETTLING):
                continue
            sl = w.info.close_ts - now_s
            if now_s < w.info.open_ts:
                continue
            if sl <= 0:
                if w.state in (WState.POSITIONED, WState.FLAT, WState.WATCH, WState.ARMED,
                               WState.DISCOVERED, WState.ORDER_PENDING):
                    w.state = WState.SETTLING
                continue
            if w.state == WState.DISCOVERED:
                w.state = WState.WATCH
            if w.state == WState.WATCH and sl <= e.secs_left_max:
                w.state = WState.ARMED
            if w.state == WState.ARMED and sl < e.secs_left_min:
                w.state = WState.FLAT
                self.sink("decisions", {"ticker": w.info.ticker, "ts_ns": now_ns, "action": "skip",
                                        "reasons": "window_expired_without_entry"})
            book = self.books.book(w.info.ticker)
            if w.state in (WState.WATCH, WState.ARMED) and sec != w.last_snapshot_sec and sec % self.snapshot_every_s == 0:
                w.last_snapshot_sec = sec
                fv, sigma = self.model_for(w, now_ns)
                if fv is not None:
                    ya, na = book.best_ask("yes"), book.best_ask("no")
                    self.sink("model_snapshots", {
                        "ticker": w.info.ticker, "ts": sec, "secs_left": round(sl, 3), "mu": fv.mu, "sd": fv.sd,
                        "p_up": fv.p_up, "sigma": sigma, "z": fv.z, "mid": book.mid(),
                        "yes_ask": ya[0] / PP_PER_DOLLAR if ya else None,
                        "no_ask": na[0] / PP_PER_DOLLAR if na else None,
                        "book_valid": book.valid, "live_venues": live_venues,
                    })
            if w.state != WState.ARMED:
                continue
            fv, sigma = self.model_for(w, now_ns)
            inputs = StrategyInputs(
                now_ns=now_ns, market=w.info, book=book, fv=fv, sigma=sigma, live_venues=live_venues,
                blackout=self._blackout(now_s, sl), bankroll_usd=self.guard.bankroll, already_acted=False,
            )
            d: Decision = decide(inputs, self.cfg)
            if d.intent is None:
                continue
            verdict = self.guard.review(d.intent)
            row = {"ticker": w.info.ticker, "ts_ns": now_ns, "action": "intent",
                   "verdict": verdict.reason, "intent": asdict(d.intent), "snapshot": d.snapshot}
            self.sink("decisions", row)
            if verdict.approved is None:
                continue  # stays ARMED; vetoes are transient (e.g. stale feed) or latched in guard
            w.state = WState.ORDER_PENDING
            w.outcome = verdict.approved.outcome
            w.decision_snapshot = d.snapshot
            self.guard.record_order(w.info.ticker)
            self.pending_intents.append((verdict.approved, d.snapshot))

    def take_intents(self) -> list[tuple[OrderIntent, dict]]:
        out, self.pending_intents = self.pending_intents, []
        return out

    def bind_order(self, ticker: str, client_order_id: str) -> None:
        self.windows[ticker].client_order_id = client_order_id

    def on_order_result(self, r: OrderResult) -> None:
        w = self.windows.get(r.ticker)
        if w is None:
            return
        self.sink("orders", {k: (str(v) if isinstance(v, Decimal) else v) for k, v in asdict(r).items()})
        if r.status == "rejected":
            self.guard.on_reject()
        if r.filled_cc > 0:
            w.filled_cc, w.avg_price_pp, w.fee_usd = r.filled_cc, r.avg_price_pp, r.fee_usd
            self.guard.record_fill(r.ticker)
            w.state = WState.POSITIONED if w.state == WState.ORDER_PENDING else w.state
        elif r.status == "unknown":
            # Outcome not confirmed: treat as possibly positioned; reconcile at settlement.
            w.state = WState.POSITIONED
        elif w.state == WState.ORDER_PENDING:
            w.state = WState.FLAT

    def on_settlement(self, ticker: str, result: str, settle_value: Any = None) -> None:
        w = self.windows.get(ticker)
        if w is None or w.state == WState.DONE or ticker in self.settled:
            return
        self.settled.add(ticker)
        w.result = result
        pnl = 0.0
        if w.filled_cc > 0 and w.outcome:
            contracts = w.filled_cc / 100
            payout = contracts * (1.0 if result == w.outcome else 0.0)
            cost = contracts * w.avg_price_pp / PP_PER_DOLLAR
            pnl = payout - cost - float(w.fee_usd)
            self.guard.record_settlement(ticker, pnl)
        w.pnl_usd = pnl
        self.sink("settlements", {
            "ticker": ticker, "result": result, "settle_value": settle_value, "outcome": w.outcome,
            "filled_cc": w.filled_cc, "avg_price_pp": w.avg_price_pp, "fee_usd": str(w.fee_usd),
            "pnl_usd": round(pnl, 6), "close_ts": w.info.close_ts, "strike": w.info.strike,
            "entry_secs_left": w.decision_snapshot.get("secs_left"),
            "p_side": (w.decision_snapshot.get("p_up") if w.outcome == "yes"
                       else (1 - w.decision_snapshot["p_up"]) if w.outcome and "p_up" in w.decision_snapshot else None),
        })
        w.state = WState.DONE

    def prune(self, now_s: float, keep_s: float = 3600) -> None:
        for t in [t for t, w in self.windows.items() if w.state == WState.DONE and w.info.close_ts < now_s - keep_s]:
            del self.windows[t]
            self.books.books.pop(t, None)
