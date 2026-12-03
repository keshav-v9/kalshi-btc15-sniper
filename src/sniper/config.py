"""Typed config loaded from YAML, with a small set of environment overrides.

Secrets never live in YAML: KALSHI_KEY_ID and KALSHI_KEY_PATH come from the
environment (or a .env file the operator creates with mode 600).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, fields, is_dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

REST_BASE = {
    "demo": "https://external-api.demo.kalshi.co/trade-api/v2",
    "prod": "https://external-api.kalshi.com/trade-api/v2",
}
WS_URL = {
    "demo": "wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2",
    "prod": "wss://external-api-ws.kalshi.com/trade-api/ws/v2",
}
WS_SIGN_PATH = "/trade-api/ws/v2"


@dataclass(frozen=True)
class Entry:
    secs_left_min: float = 15
    secs_left_max: float = 90
    price_min_cents: float = 85
    price_max_cents: float = 97
    min_edge_cents: float = 2.0
    min_z: float = 1.0
    max_spread_cents: float = 3
    min_live_venues: int = 3
    max_feed_staleness_ms: int = 2000
    max_book_staleness_ms: int = 1000


@dataclass(frozen=True)
class Index:
    source: str = "proxy"
    outlier_pct: float = 0.005
    venues: tuple[str, ...] = ("coinbase", "kraken", "bitstamp", "gemini", "bullish", "cryptocom")


@dataclass(frozen=True)
class Model:
    dist: str = "normal"
    t_dof: float = 5
    vol_return_s: int = 5
    vol_halflife_s: float = 300
    vol_slow_window_s: float = 3600
    vol_blend_fast: float = 0.7
    vol_floor_pctile: float = 10
    vol_floor_lookback_s: float = 604800
    vol_min_per_s_usd: float = 0.5
    jump_sigma: float = 5
    jump_inflate: float = 1.5
    jump_guard_s: float = 120
    proxy_delta_usd: float | None = None
    proxy_delta_default_usd: float = 5.0


@dataclass(frozen=True)
class Sizing:
    fixed_contracts: float | None = 20
    kelly_fraction: float = 0.25
    max_risk_pct_per_window: float = 0.02
    max_contracts: float = 200


@dataclass(frozen=True)
class Risk:
    max_daily_loss_pct: float = 0.06
    max_weekly_dd_pct: float = 0.15
    max_consecutive_losses: int = 4
    consecutive_loss_pause_s: float = 7200
    max_orders_per_window: int = 2
    max_open_positions: int = 1
    ws_dead_s: float = 5  # legacy: a dropped Kalshi socket used to latch a kill after this long
    # A dropped Kalshi socket blocks entries at once (never latches) and keeps blocking for
    # this long after it reconnects, so books are re-snapshotted before trading resumes.
    ws_resume_after_s: float = 60
    max_clock_drift_ms: float = 250
    max_rejects: int = 3
    reject_window_s: float = 600
    kill_file: str = "KILL"
    # Kill (latched) once this many trades have settled and total P&L is below zero.
    # None = off. The tiny live run sets 4.
    stop_if_negative_after_trades: int | None = None


@dataclass(frozen=True)
class Blackouts:
    macro_minutes: float = 10
    calendar_file: str = "config/macro_calendar.csv"
    maintenance_weekday: int = 3
    maintenance_start: str = "03:00"
    maintenance_end: str = "05:00"


@dataclass(frozen=True)
class Fees:
    taker_coeff: Decimal = Decimal("0.07")
    maker_coeff: Decimal = Decimal("0")
    rounding_usd: Decimal = Decimal("0.01")


@dataclass(frozen=True)
class Exec:
    order_timeout_s: float = 2.0
    self_trade_prevention: str = "taker_at_cross"


@dataclass(frozen=True)
class Sim:
    latency_ms: float = 150
    queue_share: float = 0.5


@dataclass(frozen=True)
class Kalshi:
    rest_rate_per_s: float = 8
    ws_update_interval_ms: int = 0


@dataclass(frozen=True)
class Paths:
    data_dir: str = "data"
    ledger: str = "data/ledger.sqlite"


@dataclass(frozen=True)
class Config:
    env: str = "demo"
    series: str = "KXBTC15M"
    mode: str = "paper"
    entry: Entry = field(default_factory=Entry)
    index: Index = field(default_factory=Index)
    model: Model = field(default_factory=Model)
    sizing: Sizing = field(default_factory=Sizing)
    risk: Risk = field(default_factory=Risk)
    blackouts: Blackouts = field(default_factory=Blackouts)
    fees: Fees = field(default_factory=Fees)
    exec: Exec = field(default_factory=Exec)
    sim: Sim = field(default_factory=Sim)
    kalshi: Kalshi = field(default_factory=Kalshi)
    paths: Paths = field(default_factory=Paths)

    @property
    def rest_base(self) -> str:
        return REST_BASE[self.env]

    @property
    def ws_url(self) -> str:
        return WS_URL[self.env]


def _build(cls: type, data: dict[str, Any]) -> Any:
    known = {f.name: f for f in fields(cls)}
    unknown = set(data) - set(known)
    if unknown:
        raise ValueError(f"unknown config keys for {cls.__name__}: {sorted(unknown)}")
    kwargs: dict[str, Any] = {}
    for name, value in data.items():
        default = getattr(cls(), name)
        if is_dataclass(default) and isinstance(value, dict):
            kwargs[name] = _build(type(default), value)
        elif isinstance(default, Decimal):
            kwargs[name] = Decimal(str(value))
        elif isinstance(default, tuple):
            kwargs[name] = tuple(value)
        else:
            kwargs[name] = value
    return cls(**kwargs)


def load_config(path: str | Path = "config/default.yaml", env: dict[str, str] | None = None) -> Config:
    """Load YAML then apply ENV / MODE overrides. Validates enum-like fields."""
    env = dict(os.environ) if env is None else env
    data = yaml.safe_load(Path(path).read_text()) or {}
    if "ENV" in env:
        data["env"] = env["ENV"]
    if "MODE" in env:
        data["mode"] = env["MODE"]
    if env.get("INDEX_SOURCE"):
        data.setdefault("index", {})["source"] = env["INDEX_SOURCE"]
    if env.get("LEDGER_PATH"):
        data.setdefault("paths", {})["ledger"] = env["LEDGER_PATH"]
    cfg: Config = _build(Config, data)
    if cfg.env not in REST_BASE:
        raise ValueError(f"env must be demo|prod, got {cfg.env!r}")
    if cfg.mode not in ("paper", "live"):
        raise ValueError(f"mode must be paper|live, got {cfg.mode!r}")
    if cfg.model.dist not in ("normal", "student_t"):
        raise ValueError(f"model.dist must be normal|student_t, got {cfg.model.dist!r}")
    if cfg.index.source not in ("proxy", "kalshi_brti"):
        raise ValueError(f"index.source must be proxy|kalshi_brti, got {cfg.index.source!r}")
    return cfg


def load_dotenv(path: str | Path = ".env") -> None:
    """Minimal .env loader (KEY=VALUE lines). Never logs values; existing env wins."""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
