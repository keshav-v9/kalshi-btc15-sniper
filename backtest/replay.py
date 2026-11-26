"""Event-driven replay through the exact live Engine.

All recorded streams are merged by receive time (what the bot would have known),
the SimClock is set to each event's time, and the same Engine, strategy and
risk guard decide. A SimOrderManager fills after the configured latency against
the book as it stood at that moment, with queue competition and exact fees.
Settlement uses Kalshi's recorded result, never the proxy.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace

import orjson

from sniper.clock import NS_PER_S, SimClock
from sniper.config import Config, Sim
from sniper.engine import Engine
from sniper.exec.sim_order_manager import SimOrderManager
from sniper.feeds.spot import ADAPTERS
from sniper.rawio import merge_streams, read_venue
from sniper.risk.guard import RiskGuard
from sniper.strategy.blackout import BlackoutCalendar

TICK_NS = 250_000_000  # heartbeat so windows advance through quiet periods


@dataclass
class ReplayResult:
    tables: dict[str, list[dict]] = field(default_factory=lambda: defaultdict(list))
    events: int = 0
    final_bankroll: float = 0.0


class Collector:
    def __init__(self, keep: set[str] | None = None) -> None:
        self.tables: dict[str, list[dict]] = defaultdict(list)
        self.keep = keep

    def __call__(self, table: str, row: dict) -> None:
        if self.keep is None or table in self.keep:
            self.tables[table].append(row)


def recorded_events(data_dir: str, start: str, end: str, venues: Iterable[str]) -> Iterator[tuple[int, str, bytes]]:
    streams = {v: read_venue(data_dir, v, start, end) for v in ["kalshi", *venues]}
    return merge_streams(streams)


def replay(
    events: Iterable[tuple[int, str, bytes]],
    cfg: Config,
    bankroll_usd: float = 500.0,
    latency_ms: float | None = None,
    queue_share: float | None = None,
    blackouts: BlackoutCalendar | None = None,
    keep_tables: set[str] | None = None,
) -> ReplayResult:
    sim = cfg.sim
    if latency_ms is not None or queue_share is not None:
        sim = Sim(latency_ms if latency_ms is not None else sim.latency_ms,
                  queue_share if queue_share is not None else sim.queue_share)
    cfg = replace(cfg, sim=sim)
    clock = SimClock(0)
    started = False
    col = Collector(keep_tables)
    adapters = {name: cls() for name, cls in ADAPTERS.items()}
    guard = engine = None
    om = SimOrderManager(sim.latency_ms, sim.queue_share, cfg.fees.taker_coeff, cfg.fees.rounding_usd)
    n = 0
    next_tick = 0

    def drain(now_ns: int) -> None:
        nonlocal next_tick
        # Heartbeats and order fills that fall due before this event, in time order.
        while True:
            due = om.next_due_ns()
            nxt = min(x for x in (due, next_tick) if x is not None)
            if nxt > now_ns:
                return
            clock.set(max(clock.now_ns(), nxt))
            if due is not None and due == nxt:
                for r in om.poll(nxt, engine.books.books):
                    engine.on_order_result(r)
            else:
                engine.tick(nxt)
                next_tick += TICK_NS
            for intent, _snap in engine.take_intents():
                coid = om.submit(intent, clock.now_ns())
                engine.bind_order(intent.ticker, coid)

    for recv_ns, venue, raw in events:
        if not started:
            clock.set(recv_ns)
            guard = RiskGuard(cfg, clock, bankroll_usd, kill_file="/nonexistent/KILL")
            engine = Engine(cfg, clock, guard, sink=col, blackouts=blackouts)
            next_tick = (recv_ns // TICK_NS + 1) * TICK_NS
            started = True
        drain(recv_ns)
        clock.set(max(clock.now_ns(), recv_ns))
        msg = orjson.loads(raw)
        if venue == "kalshi":
            engine.on_kalshi(msg, recv_ns)
        else:
            ad = adapters.get(venue)
            if ad is not None:
                for tob in ad.parse(msg, recv_ns):
                    engine.on_spot(tob)
        for intent, _snap in engine.take_intents():
            coid = om.submit(intent, recv_ns)
            engine.bind_order(intent.ticker, coid)
        n += 1
    if started:
        drain(clock.now_ns() + 5 * NS_PER_S)
    res = ReplayResult(col.tables, n, guard.bankroll if guard else bankroll_usd)
    return res
