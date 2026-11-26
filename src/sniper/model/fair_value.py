"""Settlement-aware fair value for KXBTC15M. Pure functions only.

Settlement: YES iff the average of the 60 one-second BRTI prints in (T-60, T]
is >= K (``strike_type: greater_or_equal``), where K = market ``floor_strike``.
Prints are at seconds T-59 ... T.

Let k prints be observed (mean A_bar) and m = 60 - k remain, with the next print
``f`` seconds from now (0 < f <= 1 inside the window, f = tau + 1 before it,
tau = seconds until the window starts). Under a driftless random walk with
per-second dollar vol sigma, future print j sits at offset f + j - 1, so

    mu     = (k * A_bar + m * S) / 60
    Var(A) = sigma^2 / 60^2 * sum_{i,j<=m} min(f+i-1, f+j-1)
           = sigma^2 / 3600 * (m^2 (f - 1) + m (m+1)(2m+1) / 6)

which reduces to the spec's Phase A  sigma^2 (tau + 20.5)            (k=0, m=60)
and Phase B                          sigma^2 m(m+1)(2m+1) / (6*60^2) (f=1).

P(Up) = F((mu - K) / sqrt(Var + delta^2)), F = normal CDF or unit-variance t.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from scipy.stats import norm
from scipy.stats import t as student_t

WINDOW = 60


@dataclass(frozen=True)
class WindowState:
    """What is known about the closing average at time ``now_s``."""

    k: int  # prints observed in the averaging window
    m: int  # prints remaining
    a_bar: float | None  # mean of observed prints (None if k == 0)
    f: float  # seconds until the next print in the window (>= 0)


@dataclass(frozen=True)
class FairValue:
    mu: float
    sd: float  # sqrt(Var + delta^2)
    sd_model: float  # sqrt(Var) without proxy error
    p_up: float
    z: float  # (mu - K) / sd
    k: int
    m: int


def window_state(now_s: float, close_ts: int, observed: list[float]) -> WindowState:
    """Build the window state from the close time and prints already observed.

    ``observed`` are the index prints at seconds T-59..floor(now) (may be shorter
    if the index had gaps; then the observed mean is used for the elapsed part).
    """
    start = close_ts - WINDOW  # prints at start+1 .. close_ts
    elapsed = min(WINDOW, max(0, math.floor(now_s) - start))
    m = WINDOW - elapsed
    next_print = start + elapsed + 1
    f = max(0.0, next_print - now_s)
    a_bar = sum(observed) / len(observed) if observed and elapsed > 0 else None
    return WindowState(k=elapsed, m=m, a_bar=a_bar, f=f)


def closing_mean(ws: WindowState, spot: float) -> float:
    if ws.k == 0 or ws.a_bar is None:
        return spot
    return (ws.k * ws.a_bar + ws.m * spot) / WINDOW


def closing_variance(ws: WindowState, sigma: float) -> float:
    """Var of the closing average given per-second dollar vol ``sigma``."""
    m = ws.m
    if m <= 0:
        return 0.0
    s = m * m * (ws.f - 1.0) + m * (m + 1) * (2 * m + 1) / 6.0
    return max(0.0, sigma * sigma * s / (WINDOW * WINDOW))


def cdf(z: float, dist: str = "normal", dof: float = 5.0) -> float:
    if dist == "normal":
        return float(norm.cdf(z))
    if dist == "student_t":
        if dof <= 2:
            raise ValueError("t dof must be > 2 for unit variance")
        return float(student_t.cdf(z * math.sqrt(dof / (dof - 2.0)), dof))
    raise ValueError(dist)


def fair_value(
    ws: WindowState,
    spot: float,
    strike: float,
    sigma: float,
    delta: float,
    dist: str = "normal",
    dof: float = 5.0,
) -> FairValue:
    mu = closing_mean(ws, spot)
    var = closing_variance(ws, sigma)
    sd_model = math.sqrt(var)
    sd = math.sqrt(var + delta * delta)
    diff = mu - strike
    if sd <= 0:
        p = 1.0 if diff >= 0 else 0.0
        z = math.copysign(math.inf, diff) if diff != 0 else 0.0
    else:
        z = diff / sd
        p = cdf(z, dist, dof)
    return FairValue(mu=mu, sd=sd, sd_model=sd_model, p_up=p, z=z, k=ws.k, m=ws.m)


def naive_close_sd(secs_left: float, sigma: float) -> float:
    """SD of a naive model that treats settlement as the spot at close."""
    return sigma * math.sqrt(max(0.0, secs_left))
