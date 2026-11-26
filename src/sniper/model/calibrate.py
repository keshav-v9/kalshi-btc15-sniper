"""Calibration tools: Brier, log loss, reliability bins, isotonic and Platt fits.

Fit calibrators on the training period only, per seconds-left bucket, then apply
them out of sample. The model earns the right to trade only in buckets where it
beats the market mid out of sample (Gate 2).
"""

from __future__ import annotations

import math
from bisect import bisect_right
from dataclasses import dataclass

import numpy as np
from scipy.optimize import minimize

# (label, low_exclusive_s, high_inclusive_s) on seconds left to close.
BUCKETS: list[tuple[str, float, float]] = [
    (">5m", 300, math.inf),
    ("5m-90s", 90, 300),
    ("90-30s", 30, 90),
    ("<30s", 0, 30),
]
EPS = 1e-6


def bucket_of(secs_left: float) -> str | None:
    for name, lo, hi in BUCKETS:
        if lo < secs_left <= hi:
            return name
    return None


def brier(p: np.ndarray, y: np.ndarray) -> float:
    p, y = np.asarray(p, float), np.asarray(y, float)
    return float(np.mean((p - y) ** 2))


def log_loss(p: np.ndarray, y: np.ndarray) -> float:
    p = np.clip(np.asarray(p, float), EPS, 1 - EPS)
    y = np.asarray(y, float)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))


def reliability(p: np.ndarray, y: np.ndarray, n_bins: int = 10) -> list[tuple[float, float, int]]:
    """(mean predicted, observed frequency, count) per equal-width bin."""
    p, y = np.asarray(p, float), np.asarray(y, float)
    edges = np.linspace(0, 1, n_bins + 1)
    idx = np.clip(np.digitize(p, edges[1:-1]), 0, n_bins - 1)
    out = []
    for b in range(n_bins):
        mask = idx == b
        if mask.any():
            out.append((float(p[mask].mean()), float(y[mask].mean()), int(mask.sum())))
    return out


@dataclass(frozen=True)
class Isotonic:
    """Pool-adjacent-violators fit; predicts by step interpolation."""

    xs: tuple[float, ...]
    ys: tuple[float, ...]

    @classmethod
    def fit(cls, p: np.ndarray, y: np.ndarray) -> Isotonic:
        order = np.argsort(p, kind="mergesort")
        x, t = np.asarray(p, float)[order], np.asarray(y, float)[order]
        blocks: list[list[float]] = []  # [sum_y, n, x_max]
        for xi, yi in zip(x, t, strict=True):
            blocks.append([yi, 1.0, xi])
            while len(blocks) > 1 and blocks[-2][0] / blocks[-2][1] > blocks[-1][0] / blocks[-1][1]:
                s, n, xm = blocks.pop()
                blocks[-1][0] += s
                blocks[-1][1] += n
                blocks[-1][2] = xm
        return cls(tuple(b[2] for b in blocks), tuple(b[0] / b[1] for b in blocks))

    def predict(self, p: float) -> float:
        i = bisect_right(self.xs, p)
        i = min(i, len(self.ys) - 1)
        return float(np.clip(self.ys[i], EPS, 1 - EPS))


@dataclass(frozen=True)
class Platt:
    """Logistic recalibration on the logit of the model probability."""

    a: float
    b: float

    @classmethod
    def fit(cls, p: np.ndarray, y: np.ndarray) -> Platt:
        z = np.log(np.clip(p, EPS, 1 - EPS) / (1 - np.clip(p, EPS, 1 - EPS)))
        y = np.asarray(y, float)

        def nll(w: np.ndarray) -> float:
            q = 1 / (1 + np.exp(-(w[0] * z + w[1])))
            q = np.clip(q, EPS, 1 - EPS)
            return float(-np.sum(y * np.log(q) + (1 - y) * np.log(1 - q)))

        res = minimize(nll, np.array([1.0, 0.0]), method="L-BFGS-B")
        return cls(float(res.x[0]), float(res.x[1]))

    def predict(self, p: float) -> float:
        p = min(max(p, EPS), 1 - EPS)
        z = math.log(p / (1 - p))
        return 1 / (1 + math.exp(-(self.a * z + self.b)))


def score_table(rows: list[dict]) -> list[dict]:
    """rows: dicts with secs_left, p_model, p_mid, p_ask (optional), y.

    Returns one dict per bucket with Brier and log loss for model vs mid (and ask).
    """
    out = []
    for name, lo, hi in BUCKETS:
        sel = [r for r in rows if lo < r["secs_left"] <= hi and r.get("p_mid") is not None]
        if not sel:
            continue
        y = np.array([r["y"] for r in sel], float)
        pm = np.array([r["p_model"] for r in sel], float)
        pk = np.array([r["p_mid"] for r in sel], float)
        row = {
            "bucket": name,
            "n": len(sel),
            "brier_model": brier(pm, y),
            "brier_mid": brier(pk, y),
            "logloss_model": log_loss(pm, y),
            "logloss_mid": log_loss(pk, y),
        }
        asks = [r for r in sel if r.get("p_ask") is not None]
        if asks:
            ya = np.array([r["y"] for r in asks], float)
            row["brier_ask"] = brier(np.array([r["p_ask"] for r in asks], float), ya)
        out.append(row)
    return out
