"""Risk guard: hard limits and kill switches. Every order intent passes through
``review()`` before reaching an order manager; there is no other path.

Deterministic: time comes from the injected clock; state changes only through
the ``record_*`` / ``on_*`` methods. ``to_state()``/``from_state()`` let the app
persist it in the ledger across restarts (a weekly-drawdown halt survives).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from pathlib import Path

from sniper.clock import NS_PER_MS, NS_PER_S, Clock
from sniper.config import Config
from sniper.fees import order_fee
from sniper.strategy.blackout import utc_day, utc_week
from sniper.strategy.sniper import OrderIntent
from sniper.units import CC_PER_CONTRACT, PP_PER_DOLLAR


@dataclass(frozen=True)
class Verdict:
    approved: OrderIntent | None
    reason: str  # "ok", "shrunk:<why>", or the veto reason


class RiskGuard:
    def __init__(self, cfg: Config, clock: Clock, bankroll_usd: float, kill_file: str | None = None) -> None:
        self.cfg = cfg
        self.clock = clock
        self.kill_file = Path(kill_file if kill_file is not None else cfg.risk.kill_file)
        self.bankroll = bankroll_usd
        now_s = clock.now_ns() / NS_PER_S
        self.day = utc_day(now_s)
        self.day_start_bankroll = bankroll_usd
        self.week = utc_week(now_s)
        self.week_peak = bankroll_usd
        self.consecutive_losses = 0
        self.trades_settled = 0  # lifetime, persisted: feeds stop_if_negative_after_trades
        self.total_pnl = 0.0
        self.pause_until_s = 0.0
        self.halted_reason: str | None = None  # manual review required
        self.day_halt = False
        self.killed_reason: str | None = None
        self.rejects: deque[float] = deque()
        self.orders_this_window: dict[str, int] = {}
        self.open_positions: set[str] = set()
        # health inputs, updated by the app / replay driver
        self.ws_connected = True
        self.ws_down_since_s: float | None = None
        self.ws_up_since_s: float | None = None  # set on reconnect: starts the resume wait
        self.live_venues = 99
        self.clock_drift_ms = 0.0
        self.unknown_position = False

    # ---- health inputs ------------------------------------------------------------
    def _now_s(self) -> float:
        return self.clock.now_ns() / NS_PER_S

    def on_ws_state(self, connected: bool) -> None:
        if connected and not self.ws_connected:
            self.ws_up_since_s = self._now_s()
        self.ws_connected = connected
        if connected:
            self.ws_down_since_s = None
        elif self.ws_down_since_s is None:
            self.ws_down_since_s = self._now_s()

    def on_live_venues(self, n: int) -> None:
        self.live_venues = n

    def on_clock_drift(self, drift_ms: float) -> None:
        self.clock_drift_ms = drift_ms

    def on_unknown_position(self, ticker: str) -> None:
        self.unknown_position = True
        self.kill(f"unknown_position:{ticker}")

    def on_reject(self) -> None:
        now = self._now_s()
        self.rejects.append(now)
        while self.rejects and self.rejects[0] < now - self.cfg.risk.reject_window_s:
            self.rejects.popleft()
        if len(self.rejects) > self.cfg.risk.max_rejects:
            self.kill("too_many_rejects")

    def kill(self, reason: str) -> None:
        if self.killed_reason is None:
            self.killed_reason = reason

    def clear_kill(self) -> None:
        """Operator action only (after reviewing logs)."""
        self.killed_reason = None
        self.unknown_position = False

    def clear_halt(self) -> None:
        """Operator action after a weekly-drawdown review."""
        self.halted_reason = None
        self.week_peak = self.bankroll

    # ---- P&L bookkeeping ------------------------------------------------------------
    def _roll_periods(self) -> None:
        now_s = self._now_s()
        d, w = utc_day(now_s), utc_week(now_s)
        if d != self.day:
            self.day, self.day_start_bankroll, self.day_halt = d, self.bankroll, False
        if w != self.week:
            self.week, self.week_peak = w, max(self.week_peak, self.bankroll)

    def record_order(self, ticker: str) -> None:
        self.orders_this_window[ticker] = self.orders_this_window.get(ticker, 0) + 1

    def record_fill(self, ticker: str) -> None:
        self.open_positions.add(ticker)

    def record_settlement(self, ticker: str, pnl_usd: float) -> None:
        self._roll_periods()
        self.open_positions.discard(ticker)
        self.orders_this_window.pop(ticker, None)
        self.bankroll += pnl_usd
        self.week_peak = max(self.week_peak, self.bankroll)
        r = self.cfg.risk
        if pnl_usd < 0:
            self.consecutive_losses += 1
            if self.consecutive_losses >= r.max_consecutive_losses:
                self.pause_until_s = self._now_s() + r.consecutive_loss_pause_s
                self.consecutive_losses = 0
        elif pnl_usd > 0:
            self.consecutive_losses = 0
        if self.day_start_bankroll - self.bankroll >= r.max_daily_loss_pct * self.day_start_bankroll:
            self.day_halt = True
        if self.week_peak - self.bankroll >= r.max_weekly_dd_pct * self.week_peak:
            self.halted_reason = "weekly_drawdown"
        self.trades_settled += 1
        self.total_pnl += pnl_usd
        n = r.stop_if_negative_after_trades
        if n is not None and self.trades_settled >= n and self.total_pnl < -1e-9:
            self.kill(f"negative_after_{self.trades_settled}_trades")

    # ---- the gate -----------------------------------------------------------------
    def blocking_reason(self) -> str | None:
        """Why no new entries are allowed right now (None = allowed)."""
        self._roll_periods()
        r = self.cfg.risk
        now = self._now_s()
        if self.kill_file.exists():
            self.kill("kill_file")
        if self.live_venues < self.cfg.entry.min_live_venues:
            return "too_few_live_venues"  # transient: blocks, does not latch
        if abs(self.clock_drift_ms) > r.max_clock_drift_ms:
            self.kill("clock_drift")
        if self.killed_reason:
            return f"killed:{self.killed_reason}"
        if self.halted_reason:
            return f"halted:{self.halted_reason}"
        if self.day_halt:
            return "daily_loss_limit"
        if now < self.pause_until_s:
            return "consecutive_loss_pause"
        # Transient, never latched: Wi-Fi drops on a laptop are routine. Trading resumes by
        # itself once the socket has been back for ws_resume_after_s.
        if not self.ws_connected:
            return "kalshi_ws_down"
        if self.ws_up_since_s is not None and now - self.ws_up_since_s < r.ws_resume_after_s:
            return "kalshi_ws_recovering"
        if len(self.open_positions) >= r.max_open_positions:
            return "max_open_positions"
        return None

    def review(self, intent: OrderIntent) -> Verdict:
        why = self.blocking_reason()
        if why:
            return Verdict(None, why)
        if self.orders_this_window.get(intent.ticker, 0) >= self.cfg.risk.max_orders_per_window:
            return Verdict(None, "max_orders_per_window")
        s = self.cfg.sizing
        if intent.count_cc > s.max_contracts * CC_PER_CONTRACT:
            return Verdict(None, "order_size_over_max")  # rejected, not shrunk (spec)
        if intent.count_cc <= 0 or intent.price_cap_pp <= 0 or intent.price_cap_pp >= PP_PER_DOLLAR:
            return Verdict(None, "malformed_intent")
        # Max $ at risk per window: cost at the cap plus fee must fit; shrink to fit.
        budget = s.max_risk_pct_per_window * self.bankroll
        count = intent.count_cc
        while count > 0 and self._risk_usd(count, intent.price_cap_pp) > budget + 1e-9:
            count -= CC_PER_CONTRACT
        if count <= 0:
            return Verdict(None, "risk_budget_below_one_contract")
        if count < intent.count_cc:
            return Verdict(replace(intent, count_cc=count), "shrunk:max_risk_per_window")
        return Verdict(intent, "ok")

    def _risk_usd(self, count_cc: int, price_pp: int) -> float:
        cost = count_cc / CC_PER_CONTRACT * price_pp / PP_PER_DOLLAR
        fee = float(order_fee(count_cc, price_pp, self.cfg.fees.taker_coeff, self.cfg.fees.rounding_usd))
        return cost + fee

    # ---- persistence ----------------------------------------------------------------
    def to_state(self) -> dict:
        return {
            "bankroll": self.bankroll, "day": self.day, "day_start_bankroll": self.day_start_bankroll,
            "week": self.week, "week_peak": self.week_peak, "consecutive_losses": self.consecutive_losses,
            "pause_until_s": self.pause_until_s, "halted_reason": self.halted_reason, "day_halt": self.day_halt,
            "killed_reason": self.killed_reason, "trades_settled": self.trades_settled,
            "total_pnl": self.total_pnl,
        }

    # Kill reasons that are no longer kills: a dropped Kalshi socket now pauses entries
    # (kalshi_ws_down) and resumes by itself, so an old latched one must not block forever.
    RETIRED_KILLS = frozenset({"kalshi_ws_dead"})

    def load_state(self, st: dict) -> None:
        for k, v in st.items():
            if hasattr(self, k):
                setattr(self, k, v)
        if self.killed_reason in self.RETIRED_KILLS:
            self.killed_reason = None
        self._roll_periods()

    @property
    def clock_drift_limit_ns(self) -> float:
        return self.cfg.risk.max_clock_drift_ms * NS_PER_MS
