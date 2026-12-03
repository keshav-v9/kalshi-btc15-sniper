from backtest.replay import replay
from sniper.config import Config, Index
from sniper.ledger.store import Ledger
from sniper.ops.scorecard import build
from tests.synth import generate

CFG = Config(index=Index(venues=("coinbase", "kraken", "bitstamp")))


def test_scorecard_from_ledger(tmp_path):
    r = replay(iter(generate(seed=11, n_windows=6)), CFG, bankroll_usd=10_000.0)
    led = Ledger(tmp_path / "l.sqlite", "paper")
    for table in ("markets", "model_snapshots", "settlements"):
        for row in r.tables.get(table, []):
            led.write(table, row)
    text = build(led, "paper")
    n_trades = sum(1 for s in r.tables["settlements"] if s["filled_cc"] > 0)
    assert "Settled windows watched: **6**" in text
    assert "| 90-30s |" in text
    assert f"Trades: **{n_trades}**" in text and n_trades > 0
    assert text.count("| KXBTC15M-SYN-") == n_trades


def test_empty_ledger(tmp_path):
    text = build(Ledger(tmp_path / "e.sqlite", "paper"), "paper")
    assert "none yet" in text and "No paper trades yet" in text


def test_ledger_path_env_override():
    from sniper.config import load_config

    assert load_config("config/default.yaml", env={"LEDGER_PATH": "data/paper/x.sqlite"}).paths.ledger == "data/paper/x.sqlite"


def test_html_page(tmp_path):
    from sniper.ops.scorecard import to_html, write_reports

    r = replay(iter(generate(seed=11, n_windows=6)), CFG, bankroll_usd=10_000.0)
    led = Ledger(tmp_path / "l.sqlite", "paper")
    for table in ("markets", "model_snapshots", "settlements"):
        for row in r.tables.get(table, []):
            led.write(table, row)
    page = write_reports(led, "paper", tmp_path / "reports")
    doc = page.read_text()
    assert doc.startswith("<!doctype html>") and 'http-equiv="refresh"' in doc
    assert "<table>" in doc and "<b>6</b>" in doc
    assert (tmp_path / "reports" / "scorecard.md").exists()
    assert "&lt;script&gt;" in to_html("# <script>x</script>")  # text is escaped


def test_what_if_trades(tmp_path):
    from sniper.ops.scorecard import what_if_trades

    led = Ledger(tmp_path / "w.sqlite", "paper")
    def snap(t, sl, p_up, ya, na):
        led.write("model_snapshots", {"ticker": t, "ts": int(1000 - sl), "secs_left": sl, "mu": 0, "sd": 1,
                                      "p_up": p_up, "sigma": 1, "yes_ask": ya, "no_ask": na, "mid": ya - 0.01})
    def settle(t, res):
        led.write("settlements", {"ticker": t, "result": res, "outcome": None, "filled_cc": 0,
                                  "avg_price_pp": 0, "fee_usd": "0", "pnl_usd": 0.0, "close_ts": 1000})
    snap("A", 120, 0.99, 0.95, 0.06)   # before the entry window: ignored
    snap("A", 80, 0.90, 0.92, 0.09)    # favorite fires; model 0.90 < 0.92 so no edge
    snap("A", 50, 0.99, 0.95, 0.06)    # model agrees here
    settle("A", "yes")
    snap("B", 60, 0.97, 0.90, 0.11)    # both rules fire, YES loses
    settle("B", "no")
    snap("C", 60, 0.5, 0.5, 0.51)      # no favorite in range
    settle("C", "yes")
    w = what_if_trades(led)
    fav = {t["ticker"]: t for t in w["favorite"]}
    agree = {t["ticker"]: t for t in w["model_agrees"]}
    assert set(fav) == {"A", "B"} and set(agree) == {"A", "B"}
    assert fav["A"]["ask"] == 0.92 and agree["A"]["ask"] == 0.95
    # 10 lots at 0.92: fee ceil(0.07*10*.92*.08)=ceil(0.0515)=$0.06 -> 0.6c/contract
    assert abs(fav["A"]["pnl_c"] - (8 - 0.6)) < 1e-9
    assert not fav["B"]["win"] and abs(fav["B"]["pnl_c"] - (-90 - 0.7)) < 1e-9
    text = build(led, "paper")
    assert "| Buy the 85-97c favorite | 2 | 1 | 50.0% |" in text


def test_verdict_needs_two_standard_errors():
    import math

    from sniper.ops.scorecard import verdict

    assert verdict(0.05, 0.02).startswith("makes money")
    assert verdict(0.03, 0.02).startswith("no clear edge")
    assert verdict(-0.05, 0.02) == "loses money"
    assert verdict(0.05, math.nan) == "too few results to judge"


def test_summary_box(tmp_path):
    import json

    led = Ledger(tmp_path / "s.sqlite", "paper")
    text = build(led, "paper", trend_path=None)
    assert "## Summary" in text and "none yet" in text and "nothing has shown a real edge" in text
    assert text.index("## Summary") < text.index("## 1.")
    trend = {"overall": {"wobbly_rise": {"n": 500, "reached_50": 0.55, "won": 0.35, "avg_ask": 0.36,
                                         "pnl_hold_c": -2.0, "pnl_hold_c_se": 0.5}},
             "late": {"overall": {"trend_3m@2:00": {"n": 900, "won": 0.86, "avg_ask": 0.855,
                                                    "pnl_c": 1.5, "pnl_c_se": 0.3}}}}
    p = tmp_path / "t.json"
    p.write_text(json.dumps(trend))
    text = build(led, "paper", trend_path=p)
    assert "reaches 50c 55% of the time" in text and ": loses money." in text
    assert "trend 3m, 2:00 left" in text and "the late trend look profitable" in text


def test_summary_with_paper_trades():
    r = replay(iter(generate(seed=11, n_windows=6)), CFG, bankroll_usd=10_000.0)
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as d:
        led = Ledger(Path(d) / "l.sqlite", "paper")
        for table in ("markets", "model_snapshots", "settlements"):
            for row in r.tables.get(table, []):
                led.write(table, row)
        text = build(led, "paper", trend_path=None)
    assert "- **Paper trades:** " in text and "per contract:" in text
    assert "Too early to trust." in text  # 6 windows is far below the threshold


def _live_ledger(tmp_path):
    led = Ledger(tmp_path / "live.sqlite", "live")
    for i, (res, pnl) in enumerate([("yes", 0.08), ("no", -0.92)]):
        led.write("orders", {"client_order_id": f"c{i}", "ticker": f"T{i}", "status": "filled", "filled_cc": 100,
                             "avg_price_pp": 9100, "fee_usd": "0.01", "ack_latency_ms": 80.0, "error": None})
        led.write("settlements", {"ticker": f"T{i}", "result": res, "outcome": "yes", "filled_cc": 100,
                                  "avg_price_pp": 9100, "fee_usd": "0.01", "pnl_usd": pnl, "close_ts": 1_796_000_000 + i})
    led.write("orders", {"client_order_id": "c9", "ticker": "T9", "status": "filled", "filled_cc": 100,
                         "avg_price_pp": 9300, "fee_usd": "0.01", "ack_latency_ms": 80.0, "error": None})
    led.kv_set("risk_state", {"killed_reason": None, "halted_reason": None, "day_halt": False, "bankroll": 47.07})
    led.close()
    return tmp_path / "live.sqlite"


def test_real_money_section(tmp_path):
    from sniper.ops.scorecard import live_status

    path = _live_ledger(tmp_path)
    live = live_status(path)
    assert [t["ticker"] for t in live["settled"]] == ["T0", "T1"]
    assert [t["ticker"] for t in live["open"]] == ["T9"]  # filled, not yet settled
    text = build(Ledger(tmp_path / "p.sqlite", "paper"), "paper", trend_path=None, live_path=path)
    assert "- **Real money:** 2 trades, 1 won, 1 lost, total **$-0.84**." in text
    assert "## Real-money trades" in text
    assert "| open | T9 | | 1 |" in text and "bot status: not running" in text
    assert text.index("Real money:") < text.index("Model accuracy:")  # leads the summary box


def test_real_money_section_shows_a_stop(tmp_path):
    from sniper.ops.scorecard import live_status

    path = _live_ledger(tmp_path)
    led = Ledger(path, "live")
    led.kv_set("risk_state", {"killed_reason": "too_many_rejects"})
    led.close()
    assert live_status(path)["stopped"] == "too_many_rejects"
    text = build(Ledger(tmp_path / "p.sqlite", "paper"), "paper", trend_path=None, live_path=path)
    assert "Stopped: too_many_rejects." in text and "stopped (too_many_rejects)" in text


def test_no_live_run_means_no_section(tmp_path):
    text = build(Ledger(tmp_path / "p.sqlite", "paper"), "paper", trend_path=None, live_path=tmp_path / "none.sqlite")
    assert "Real money" not in text and "Real-money" not in text
    assert not (tmp_path / "none.sqlite").exists()  # read-only: never creates the live ledger


def test_live_bot_running_indicator(tmp_path):
    import time

    from sniper.ops.scorecard import live_status

    path = _live_ledger(tmp_path)
    assert live_status(path)["running"] is False  # never wrote a heartbeat

    def beat(ts):
        led = Ledger(path, "live")
        led.kv_set("heartbeat", ts)
        led.close()

    beat(1000)
    assert live_status(path, now_s=1060)["running"] is True
    assert live_status(path, now_s=1181)["running"] is False  # missed three beats
    beat(0)  # clean stop
    assert live_status(path, now_s=1060)["running"] is False

    def page():
        return build(Ledger(tmp_path / "p.sqlite", "paper"), "paper", trend_path=None, live_path=path)

    assert "**Live bot:** 🔴 **NOT RUNNING**" in page()
    beat(int(time.time()))
    assert "**Live bot:** 🟢 **RUNNING**" in page() and "running, allowed to trade" in page()
