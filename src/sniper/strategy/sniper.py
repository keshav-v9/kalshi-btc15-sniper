"""Final-minute sniper: entry rules, price cap and sizing. Pure function of inputs.

``decide(inputs, cfg)`` returns a Decision. An OrderIntent is produced only when
every entry rule passes; otherwise ``reasons`` lists every failed rule, so each
skipped window is explainable. The risk guard sits after this and may veto or
shrink, never enlarge.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

from sniper.book.orderbook import OrderBook
from sniper.config import Config
from sniper.fees import fee_per_contract
from sniper.model.fair_value import FairValue
from sniper.units import CC_PER_CONTRACT, PP_PER_DOLLAR, PriceGrid


@dataclass(frozen=True)
class MarketInfo:
    ticker: str
    open_ts: int
    close_ts: int
    strike: float  # K = floor_strike
    grid: PriceGrid


@dataclass(frozen=True)
class StrategyInputs:
    now_ns: int
    market: MarketInfo
    book: OrderBook
    fv: FairValue | None
    sigma: float | None
    live_venues: int
    blackout: str | None  # reason or None
    bankroll_usd: float
    already_acted: bool  # one decision/position per window


@dataclass(frozen=True)
class OrderIntent:
    ticker: str
    outcome: str  # yes | no
    count_cc: int
    price_cap_pp: int  # IOC limit; never pays above this
    best_ask_pp: int
    p_side: float
    edge_at_ask: float  # dollars per contract after fees
    secs_left: float


@dataclass
class Decision:
    intent: OrderIntent | None
    reasons: list[str] = field(default_factory=list)
    snapshot: dict = field(default_factory=dict)


def secs_left(now_ns: int, close_ts: int) -> float:
    return close_ts - now_ns / 1e9


def edge(p_side: float, ask_pp: int, count_cc: int, cfg: Config) -> float:
    """p - ask - fee(ask) per contract, in dollars, at the given lot size."""
    fee = fee_per_contract(count_cc, ask_pp, cfg.fees.taker_coeff, cfg.fees.rounding_usd)
    return p_side - ask_pp / PP_PER_DOLLAR - fee


def kelly_contracts_cc(p: float, a_pp: int, bankroll: float, frac: float) -> int:
    a = a_pp / PP_PER_DOLLAR
    if a >= 1 or p <= a:
        return 0
    f_star = (p - a) / (1 - a)
    stake = frac * f_star * bankroll
    return int(stake / a * CC_PER_CONTRACT)


def price_cap(
    book: OrderBook, outcome: str, p_side: float, count_cc: int, grid: PriceGrid, cfg: Config
) -> int | None:
    """Highest price where edge >= min_edge, within the price band, on the grid."""
    min_edge = cfg.entry.min_edge_cents / 100
    hi = int(cfg.entry.price_max_cents * 100)
    lo = int(cfg.entry.price_min_cents * 100)
    best = None
    for p, _q in book.ask_levels(outcome):
        if p < lo:
            continue
        if p > hi:
            break
        if edge(p_side, p, count_cc, cfg) >= min_edge - 1e-12:
            best = p
        else:
            break
    if best is None:
        return None
    return grid.floor(best) if not grid.is_valid(best) else best


def target_size_cc(p_side: float, ask_pp: int, bankroll: float, cfg: Config) -> int:
    s = cfg.sizing
    if s.fixed_contracts is not None:
        target = int(round(s.fixed_contracts * CC_PER_CONTRACT))
    else:
        target = kelly_contracts_cc(p_side, ask_pp, bankroll, s.kelly_fraction)
    # Whole contracts only: fractional fills are allowed, but lots keep fee rounding sane.
    target = (target // CC_PER_CONTRACT) * CC_PER_CONTRACT
    return max(0, min(target, int(s.max_contracts * CC_PER_CONTRACT)))


def decide(x: StrategyInputs, cfg: Config) -> Decision:
    e = cfg.entry
    sl = secs_left(x.now_ns, x.market.close_ts)
    snap: dict = {"ticker": x.market.ticker, "secs_left": round(sl, 3), "strike": x.market.strike,
                  "live_venues": x.live_venues, "sigma": x.sigma}
    if x.fv is not None:
        snap.update({k: v for k, v in asdict(x.fv).items()})
    reasons: list[str] = []

    if x.already_acted:
        return Decision(None, ["already_acted_this_window"], snap)
    if not (e.secs_left_min <= sl <= e.secs_left_max):
        reasons.append("outside_time_window")
    if x.fv is None or x.sigma is None:
        reasons.append("model_not_ready")
    if x.live_venues < e.min_live_venues:
        reasons.append("too_few_live_venues")
    if not x.book.valid or x.book.is_crossed():
        reasons.append("book_invalid")
    elif x.book.stale(x.now_ns, e.max_book_staleness_ms):
        reasons.append("book_stale")
    if x.blackout:
        reasons.append(f"blackout:{x.blackout}")
    if reasons:
        return Decision(None, reasons, snap)
    assert x.fv is not None

    best: tuple[float, OrderIntent] | None = None
    side_reasons: dict[str, list[str]] = {}
    for outcome in ("yes", "no"):
        r: list[str] = []
        p_side = x.fv.p_up if outcome == "yes" else 1.0 - x.fv.p_up
        ask = x.book.best_ask(outcome)
        snap[f"{outcome}_ask"] = ask[0] / PP_PER_DOLLAR if ask else None
        if ask is None:
            side_reasons[outcome] = ["no_ask"]
            continue
        a_pp = ask[0]
        if not (e.price_min_cents * 100 <= a_pp <= e.price_max_cents * 100):
            r.append("ask_outside_band")
        size = target_size_cc(p_side, a_pp, x.bankroll_usd, cfg)
        lot = size if size > 0 else CC_PER_CONTRACT
        ed = edge(p_side, a_pp, lot, cfg)
        snap[f"edge_{outcome}"] = round(ed, 6)
        if ed < e.min_edge_cents / 100 - 1e-12:
            r.append("edge_below_min")
        if abs(x.fv.z) < e.min_z:
            r.append("z_below_min")
        if (outcome == "yes") != (x.fv.mu >= x.market.strike):
            r.append("side_against_model_mean")
        spread = x.book.spread(outcome)
        if spread is None or spread > e.max_spread_cents * 100:
            r.append("spread_too_wide")
        if size <= 0:
            r.append("zero_size")
        if r:
            side_reasons[outcome] = r
            continue
        cap = price_cap(x.book, outcome, p_side, lot, x.market.grid, cfg)
        if cap is None:
            side_reasons[outcome] = ["no_price_cap"]
            continue
        avail = x.book.depth_up_to(outcome, cap)
        count = min(size, (avail // CC_PER_CONTRACT) * CC_PER_CONTRACT) if avail else 0
        if count <= 0:
            side_reasons[outcome] = ["no_depth_within_cap"]
            continue
        intent = OrderIntent(x.market.ticker, outcome, count, cap, a_pp, p_side, ed, sl)
        if best is None or ed > best[0]:
            best = (ed, intent)

    if best is None:
        flat = [f"{o}:{m}" for o, ms in side_reasons.items() for m in ms]
        return Decision(None, flat or ["no_side_qualifies"], snap)
    return Decision(best[1], [], snap)
