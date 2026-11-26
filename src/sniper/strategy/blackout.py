"""Scheduled blackouts: macro releases (from a CSV calendar) and Kalshi maintenance.

Calendar CSV columns: ``ts_utc,event`` with ISO-8601 UTC timestamps, e.g.
``2026-12-10T13:30:00Z,CPI``. Maintain it by hand from the BLS / Fed calendars.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class Blackout:
    start_s: float
    end_s: float
    reason: str


def load_macro_calendar(path: str | Path, minutes: float) -> list[Blackout]:
    p = Path(path)
    if not p.exists():
        return []
    out = []
    with p.open() as f:
        for row in csv.DictReader(f):
            ts = row.get("ts_utc", "").strip()
            if not ts or ts.startswith("#"):
                continue
            t = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
            out.append(Blackout(t - minutes * 60, t + minutes * 60, f"macro:{row.get('event', '').strip()}"))
    return out


def in_maintenance(now_s: float, weekday: int, start: str, end: str) -> bool:
    """Weekly maintenance window in America/New_York local time."""
    local = datetime.fromtimestamp(now_s, tz=UTC).astimezone(ET)
    if local.weekday() != weekday:
        return False
    s, e = time.fromisoformat(start), time.fromisoformat(end)
    return s <= local.time() < e


def maintenance_soon(now_s: float, weekday: int, start: str, end: str, within_s: float) -> bool:
    """True if maintenance starts within ``within_s`` (never hold into maintenance)."""
    return in_maintenance(now_s + within_s, weekday, start, end) or in_maintenance(now_s, weekday, start, end)


class BlackoutCalendar:
    def __init__(self, macro: list[Blackout], weekday: int, start: str, end: str) -> None:
        self.macro = sorted(macro, key=lambda b: b.start_s)
        self.weekday, self.start, self.end = weekday, start, end

    @classmethod
    def from_config(cls, b) -> BlackoutCalendar:  # b: config.Blackouts
        return cls(load_macro_calendar(b.calendar_file, b.macro_minutes), b.maintenance_weekday,
                   b.maintenance_start, b.maintenance_end)

    def reason(self, now_s: float, hold_s: float = 0.0) -> str | None:
        for bo in self.macro:
            if bo.start_s <= now_s <= bo.end_s:
                return bo.reason
        if maintenance_soon(now_s, self.weekday, self.start, self.end, hold_s + 60):
            return "kalshi_maintenance"
        return None


def utc_day(now_s: float) -> str:
    return datetime.fromtimestamp(now_s, tz=UTC).strftime("%Y-%m-%d")


def utc_week(now_s: float) -> str:
    d = datetime.fromtimestamp(now_s, tz=UTC)
    monday = d - timedelta(days=d.weekday())
    return monday.strftime("%Y-%m-%d")
