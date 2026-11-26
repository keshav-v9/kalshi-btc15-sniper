"""Per-second dollar volatility from the 1 s index, per the spec's five steps.

1. 5-second log returns (non-overlapping, on seconds divisible by 5).
2. EWMA variance, half-life ~300 s; per-second variance = var5 / 5.
3. Blend with a slow 60-minute estimate (70/30 by variance).
4. Floor sigma at its 10th percentile over the last 7 days (sampled per minute),
   plus an absolute floor until enough history exists.
5. Jump guard: a 5 s return beyond 5 sigma inflates sigma 1.5x for 120 s.

Deterministic: state only changes through ``update(print)``; time comes from
the prints' timestamps.
"""

from __future__ import annotations

import math
from collections import deque

import numpy as np

from sniper.index.proxy import IndexPrint


class VolEstimator:
    def __init__(
        self,
        return_s: int = 5,
        halflife_s: float = 300,
        slow_window_s: float = 3600,
        blend_fast: float = 0.7,
        floor_pctile: float = 10,
        floor_lookback_s: float = 604800,
        min_per_s_usd: float = 0.5,
        jump_sigma: float = 5,
        jump_inflate: float = 1.5,
        jump_guard_s: float = 120,
    ) -> None:
        self.return_s = return_s
        self.lam = 0.5 ** (return_s / halflife_s)
        self.blend_fast = blend_fast
        self.floor_pctile = floor_pctile
        self.min_per_s_usd = min_per_s_usd
        self.jump_sigma = jump_sigma
        self.jump_inflate = jump_inflate
        self.jump_guard_s = jump_guard_s
        self._slow: deque[float] = deque(maxlen=max(1, int(slow_window_s // return_s)))
        self._slow_sum = 0.0
        self._ewma: float | None = None
        self._last_px: dict[int, float] = {}
        self._last_price: float | None = None
        self._floor_samples: deque[float] = deque(maxlen=max(1, int(floor_lookback_s // 60)))
        self._floor_value = 0.0
        self._last_floor_min: int | None = None
        self.jump_until: int = -1
        self.n_returns = 0

    # ---- state ------------------------------------------------------------------
    def _var5_blend(self) -> float | None:
        if self._ewma is None:
            return None
        if not self._slow:
            return self._ewma
        slow = self._slow_sum / len(self._slow)
        return self.blend_fast * self._ewma + (1 - self.blend_fast) * slow

    def ret_vol_per_s(self) -> float | None:
        """Per-second log-return vol before floor and jump inflation."""
        v5 = self._var5_blend()
        return None if v5 is None else math.sqrt(v5 / self.return_s)

    def update(self, p: IndexPrint) -> None:
        self._last_price = p.value
        ts = p.ts_sec
        self._last_px[ts] = p.value
        prev_ts = ts - self.return_s
        if ts % self.return_s == 0 and prev_ts in self._last_px:
            r = math.log(p.value / self._last_px[prev_ts])
            v5 = self._var5_blend()
            if v5 is not None and self.n_returns >= 12 and abs(r) > self.jump_sigma * math.sqrt(v5):
                self.jump_until = ts + int(self.jump_guard_s)
            r2 = r * r
            self._ewma = r2 if self._ewma is None else self.lam * self._ewma + (1 - self.lam) * r2
            if len(self._slow) == self._slow.maxlen:
                self._slow_sum -= self._slow[0]
            self._slow.append(r2)
            self._slow_sum += r2
            self.n_returns += 1
        # keep only what the return lookback needs
        for old in [t for t in self._last_px if t < ts - self.return_s]:
            del self._last_px[old]
        minute = ts // 60
        if minute != self._last_floor_min:
            self._last_floor_min = minute
            rv = self.ret_vol_per_s()
            if rv is not None:
                self._floor_samples.append(rv)
                self._floor_value = float(np.percentile(self._floor_samples, self.floor_pctile))

    def in_jump_guard(self, ts_sec: float) -> bool:
        return ts_sec < self.jump_until

    def sigma_usd(self, ts_sec: float, price: float | None = None) -> float | None:
        """Per-second dollar vol for the model, with floor and jump inflation."""
        rv = self.ret_vol_per_s()
        px = price if price is not None else self._last_price
        if rv is None or px is None:
            return None
        rv = max(rv, self._floor_value)
        sigma = max(rv * px, self.min_per_s_usd)
        if self.in_jump_guard(ts_sec):
            sigma *= self.jump_inflate
        return sigma

    @property
    def warm(self) -> bool:
        """Needs ~10 minutes of returns before the model is trusted."""
        return self.n_returns >= 120

    @classmethod
    def from_config(cls, m) -> VolEstimator:  # m: config.Model
        return cls(
            return_s=m.vol_return_s,
            halflife_s=m.vol_halflife_s,
            slow_window_s=m.vol_slow_window_s,
            blend_fast=m.vol_blend_fast,
            floor_pctile=m.vol_floor_pctile,
            floor_lookback_s=m.vol_floor_lookback_s,
            min_per_s_usd=m.vol_min_per_s_usd,
            jump_sigma=m.jump_sigma,
            jump_inflate=m.jump_inflate,
            jump_guard_s=m.jump_guard_s,
        )
