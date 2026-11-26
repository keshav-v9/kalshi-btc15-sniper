import json

from sniper.ledger.store import Ledger
from sniper.ops.scorecard import build
from sniper.research.trend_study import (
    classify,
    side_series,
    summarize,
    to_markdown,
    window_outcomes,
)


def test_classify_groups():
    assert classify([0.20, 0.18, 0.24, 0.22, 0.28]) == "wobbly_rise"   # up, down, up, up... with a dip
    assert classify([0.10, 0.12, 0.15, 0.19, 0.24]) == "steady_rise"
    assert classify([0.24, 0.22, 0.20, 0.18, 0.15]) == "no_rise"
    assert classify([0.40, 0.35, 0.45, 0.42, 0.48]) is None             # never at or below 25c
    assert classify([0.20, 0.30, 0.40, 0.45, 0.55]) is None             # already past 50c at minute 5
    assert classify([0.2, 0.3]) is None


def test_no_side_flips_bid_and_ask():
    s = side_series({1: (0.80, 0.82)}, "no")
    b, a = s[1]
    assert abs(b - 0.18) < 1e-12 and abs(a - 0.20) < 1e-12


def _window(yes_mids, result, ticker="T1", close_ts=900, spread=0.01):
    mins = {str(k): [round(m - spread / 2, 4), round(m + spread / 2, 4)] for k, m in enumerate(yes_mids, start=1)}
    return {"series": "KXTEST15M", "ticker": ticker, "open_ts": 0, "close_ts": close_ts, "result": result, "mins": mins}


def test_window_outcomes_hold_and_take_profit():
    # YES creeps up with a wobble from 20c, reaches 60c by minute 8, then wins.
    yes = [0.20, 0.18, 0.23, 0.21, 0.275, 0.35, 0.45, 0.60, 0.7, 0.8, 0.85, 0.9, 0.95, 0.97]
    out = window_outcomes(_window(yes, "yes"))
    assert len(out) == 1  # the NO side was never cheap
    o = out[0]
    assert o["side"] == "yes" and o["group"] == "wobbly_rise" and o["reached_50"] and o["won"]
    assert o["ask5"] == 0.28
    # 10 lots at 28c: fee ceil(0.07*10*.28*.72)=ceil(0.1411)=$0.15 -> 1.5c per contract
    assert abs(o["pnl_hold_c"] - (100 - 28 - 1.5)) < 1e-9
    # sold at the minute-8 bid 59.5c: exit fee ceil(0.07*10*.595*.405)=$0.17 -> 1.7c
    assert abs(o["pnl_tp_c"] - (59.5 - 28 - 1.5 - 1.7)) < 1e-6


def test_window_outcomes_no_side_and_missing_minutes():
    # YES drifts from 80c to 85c, so NO falls from 20c to 15c: NO is cheap and not rising.
    yes = [0.80, 0.81, 0.83, 0.84, 0.85] + [0.9] * 9
    out = window_outcomes(_window(yes, "yes"))
    assert [(o["side"], o["group"], o["won"]) for o in out] == [("no", "no_rise", False)]
    w = _window(yes, "yes")
    del w["mins"]["1"]
    assert window_outcomes(w) == []  # no minute-1 quote: skip, never guess
    w = _window(yes, "yes")
    del w["mins"]["3"]
    assert len(window_outcomes(w)) == 1  # interior gap is forward-filled


def test_summary_and_scorecard_section(tmp_path):
    rise = [0.20, 0.18, 0.23, 0.21, 0.275] + [0.6] * 9
    flat = [0.24, 0.22, 0.20, 0.18, 0.15] + [0.1] * 9
    ws = [_window(rise, "yes", "A", 900), _window(rise, "no", "B", 900),
          _window(flat, "no", "C", 1800)]
    res = summarize(ws)
    assert res["windows"] == 3 and res["overall"]["wobbly_rise"]["n"] == 2
    assert res["overall"]["wobbly_rise"]["won"] == 0.5
    md = "\n".join(to_markdown(res))
    assert "| Creeping up with wobbles (your pattern) | 2 | 100.0% | 50.0% |" in md
    assert "| TEST | 2 |" in md
    p = tmp_path / "trend_study.json"
    p.write_text(json.dumps(res))
    led = Ledger(tmp_path / "l.sqlite", "paper")
    assert "## 4. Pattern test" in build(led, "paper", trend_path=p)
    assert "## 4." not in build(led, "paper", trend_path=None)
    p.write_text("{half")
    assert "## 4." not in build(led, "paper", trend_path=p)  # a broken file never breaks the page


def test_late_trend_picks_rising_side():
    from sniper.research.trend_study import late_outcomes

    # YES leads (70c) but has fallen over the last 3 minutes; it rose over the last 1 minute.
    yes = [0.5] * 8 + [0.80, 0.78, 0.74, 0.68, 0.70, 0.75]  # minutes 1..14
    out = {(o["rule"], o["entry"]): o for o in late_outcomes(_window(yes, "yes"))}
    # 3:00 left = minute 12 (68c): 3-min trend vs minute 9 (80c) is down -> buy NO at 1 - 0.675
    o = out[("trend_3m", "3:00")]
    assert not o["won"] and abs(o["ask"] - 0.325) < 1e-9
    # 10 lots at 32.5c: fee ceil(0.07*10*.325*.675)=ceil(0.1536)=$0.16
    assert abs(o["pnl_c"] - (-32.5 - 1.6)) < 1e-6
    assert out[("trend_1m", "3:00")]["won"] is False   # 74 -> 68: NO
    assert out[("trend_1m", "2:00")]["won"] is True    # 68 -> 70: YES
    assert out[("leader", "2:00")]["won"] is True and abs(out[("leader", "2:00")]["ask"] - 0.705) < 1e-9


def test_late_trend_skips_flat_and_shows_in_summary():
    from sniper.research.trend_study import late_outcomes

    assert all(o["rule"] == "leader" for o in late_outcomes(_window([0.6] * 14, "yes")))
    md = "\n".join(to_markdown(summarize([_window([0.5] * 9 + [0.6, 0.7, 0.8, 0.9, 0.9], "yes")])))
    assert "## 5. Late trend" in md and "| Trending over the last 3 min | 3:00 | 1 | 100.0% |" in md
