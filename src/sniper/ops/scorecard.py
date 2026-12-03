"""Paper-trading scorecard from the ledger: is the model accurate, and do the mock
trades make money after fees?

    uv run python -m sniper.ops.scorecard            # prints and saves data/reports/scorecard.md

Two questions, answered separately:
1. Accuracy: Brier score of the model vs the market mid, per seconds-left bucket,
   over every settled window the bot watched (Gate 2 asks for the 90-15 s bucket).
2. Money: every paper trade, net cents per contract with a window-clustered SE
   and a 90% bootstrap interval (same statistics as the backtest).
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

from backtest.metrics import bootstrap_ci, clustered_mean, longest_losing_streak, max_drawdown
from sniper.fees import fee_per_contract
from sniper.ledger.store import Ledger
from sniper.model.calibrate import score_table
from sniper.units import PP_PER_DOLLAR


def calibration_rows(ledger: Ledger) -> list[dict]:
    rows = ledger.query(
        "SELECT m.secs_left, m.p_up, m.mid, m.yes_ask, s.result FROM model_snapshots m "
        "JOIN settlements s ON s.ticker = m.ticker WHERE s.result IN ('yes','no')"
    )
    return [{"secs_left": sl, "p_model": p, "p_mid": mid, "p_ask": ya, "y": 1.0 if r == "yes" else 0.0}
            for sl, p, mid, ya, r in rows]


def trades(ledger: Ledger, mode: str) -> list[dict]:
    rows = ledger.query(
        "SELECT ticker, outcome, result, filled_cc, avg_price_pp, fee_usd, pnl_usd, close_ts, row FROM settlements "
        "WHERE filled_cc > 0 AND mode = ? ORDER BY close_ts", (mode,))
    keys = ("ticker", "outcome", "result", "filled_cc", "avg_price_pp", "fee_usd", "pnl_usd", "close_ts", "row")
    return [dict(zip(keys, r, strict=True)) for r in rows]


WHAT_IF_LOT_CC = 1000  # 10 contracts per hypothetical order (fees round per order)


def what_if_trades(ledger: Ledger, secs_lo: float = 15, secs_hi: float = 90,
                   price_lo: float = 0.85, price_hi: float = 0.97) -> dict[str, list[dict]]:
    """Hypothetical one-shot entries per settled window, from logged model snapshots.

    Rules (first qualifying snapshot in the entry window, 10 contracts at the logged ask):
    * ``favorite``: buy whichever side's ask is in [price_lo, price_hi], ignore the model.
    * ``model_agrees``: same, but only when model probability - ask - fee > 0.
    No queue, latency or depth: an upper bound on what the real rules could fill.
    """
    rows = ledger.query(
        "SELECT m.ticker, m.secs_left, m.p_up, m.yes_ask, m.no_ask, s.result FROM model_snapshots m "
        "JOIN settlements s ON s.ticker = m.ticker WHERE s.result IN ('yes','no') "
        "AND m.secs_left BETWEEN ? AND ? ORDER BY m.ticker, m.secs_left DESC", (secs_lo, secs_hi))
    out: dict[str, list[dict]] = {"favorite": [], "model_agrees": []}
    done: dict[str, set[str]] = {k: set() for k in out}
    for ticker, secs_left, p_up, yes_ask, no_ask, result in rows:
        for side, ask, p in (("yes", yes_ask, p_up), ("no", no_ask, 1 - p_up)):
            if ask is None or p is None or not (price_lo <= ask <= price_hi):
                continue
            fee = fee_per_contract(WHAT_IF_LOT_CC, round(ask * PP_PER_DOLLAR))
            win = result == side
            t = {"ticker": ticker, "side": side, "secs_left": secs_left, "ask": ask, "p_model": p,
                 "fee": fee, "win": win, "pnl_c": ((1.0 if win else 0.0) - ask - fee) * 100}
            for rule, ok in (("favorite", True), ("model_agrees", p - ask - fee > 0)):
                if ok and ticker not in done[rule]:
                    out[rule].append(t)
                    done[rule].add(ticker)
    return out


def _what_if_section(ledger: Ledger) -> list[str]:
    out = ["## 3. What-if trades (looser rules, for a success rate while real trades are rare)", "",
           "One hypothetical 10-contract buy per window at the first moment the rule fires with 15-90 s left. "
           "Fills assume the full ask was available, so this is optimistic.", "",
           "| Rule | Trades | Wins | Win rate | Break-even win rate | Net c/contract | P&L (10 lots) |",
           "|---|---|---|---|---|---|---|"]
    labels = {"favorite": "Buy the 85-97c favorite", "model_agrees": "Favorite + model says any edge"}
    for rule, ts in what_if_trades(ledger).items():
        if not ts:
            out.append(f"| {labels[rule]} | 0 | | | | | |")
            continue
        wins = sum(t["win"] for t in ts)
        be = np.mean([t["ask"] + t["fee"] for t in ts])
        net = np.mean([t["pnl_c"] for t in ts])
        out.append(f"| {labels[rule]} | {len(ts)} | {wins} | {wins / len(ts):.1%} | {be:.1%} | "
                   f"{net:+.2f}c | ${sum(t['pnl_c'] for t in ts) / 10:+.2f} |")
    out += ["", "Win rate must beat the break-even rate (price + fee) to make money.", ""]
    return out


TREND_STUDY = Path("data/research/trend_study.json")


def _load_trend(path: Path | None) -> dict | None:
    if path is None or not path.exists():
        return None
    try:
        res = json.loads(path.read_text())
    except ValueError:  # half-written file: skip rather than break the page
        return None
    return res if isinstance(res, dict) and "overall" in res else None


def _trend_section(path: Path | None) -> list[str]:
    from sniper.research.trend_study import to_markdown

    res = _load_trend(path)
    if res is None:
        return []
    try:
        return to_markdown(res)
    except (KeyError, TypeError):  # old-format file
        return []


ENOUGH_WINDOWS = 300  # about 3 days: below this, accuracy differences are mostly noise


def verdict(mean: float, se: float) -> str:
    """Plain-English call on a net-per-contract result: only beyond 2 SE counts as real."""
    if not np.isfinite(mean) or not np.isfinite(se) or se <= 0:
        return "too few results to judge"
    if mean > 2 * se:
        return "makes money, more than luck explains"
    if mean < -2 * se:
        return "loses money"
    return "no clear edge either way (within luck)"


def summary(ledger: Ledger, mode: str, n_win: int, trend: dict | None) -> list[str]:
    """Rule-based plain-English summary of everything on the page (no AI, no network)."""
    out = ["## Summary", ""]
    hours = n_win / 4
    if n_win < ENOUGH_WINDOWS:
        out.append(f"- **Data so far:** {n_win} windows (~{hours:.0f} hours). Accuracy needs about {ENOUGH_WINDOWS} "
                   f"(3-4 days) before it means much.")
    else:
        out.append(f"- **Data so far:** {n_win} windows (~{hours / 24:.1f} days), enough to start judging accuracy.")
    zone = next((b for b in score_table(calibration_rows(ledger)) if b["bucket"] == "90-30s"), None)
    if zone is None:
        out.append("- **Model accuracy:** no settled windows in the trading zone yet.")
    else:
        gap = zone["brier_mid"] - zone["brier_model"]
        who = "more" if gap > 0 else "less"
        early = " Too early to trust." if n_win < ENOUGH_WINDOWS else ""
        out.append(f"- **Model accuracy:** in the last 90 s the model is {who} accurate than the market price "
                   f"(Brier {zone['brier_model']:.4f} vs {zone['brier_mid']:.4f}).{early}")
    ts = trades(ledger, mode)
    edges: list[str] = []
    if not ts:
        out.append("- **Paper trades:** none yet. The model has not found a 2c edge after fees, so it is not trading.")
    else:
        pnl = np.array([t["pnl_usd"] for t in ts])
        n = np.array([t["filled_cc"] / 100 for t in ts])
        mean, se = clustered_mean(pnl, n)
        wins = sum(t["result"] == t["outcome"] for t in ts)
        v = verdict(mean, se)
        out.append(f"- **Paper trades:** {len(ts)} trades, {wins / len(ts):.0%} won, net {mean * 100:+.2f}c per contract: {v}.")
        if v.startswith("makes"):
            edges.append("the bot's paper trades")
    fav = what_if_trades(ledger)["favorite"]
    if fav:
        wr = np.mean([t["win"] for t in fav])
        be = np.mean([t["ask"] + t["fee"] for t in fav])
        out.append(f"- **What-if (buy the favorite):** won {wr:.0%} vs {be:.0%} needed to break even over {len(fav)} "
                   f"windows{' (too few to judge)' if len(fav) < 100 else ''}.")
    if trend:
        p = trend["overall"]["wobbly_rise"]
        if p.get("n"):
            v = verdict(p["pnl_hold_c"], p["pnl_hold_c_se"])
            out.append(f"- **Early 'creeping up' pattern:** reaches 50c {p['reached_50']:.0%} of the time, but the price "
                       f"already reflects it; net {p['pnl_hold_c']:+.1f}c per contract: {v}.")
            if v.startswith("makes"):
                edges.append("the early pattern")
        late = trend.get("late", {}).get("overall", {})
        if late:
            k, best = max(((k, s) for k, s in late.items() if s.get("n")), key=lambda x: x[1]["pnl_c"],
                          default=(None, None))
            if best:
                v = verdict(best["pnl_c"], best["pnl_c_se"])
                rule, t_left = k.split("@")
                out.append(f"- **Late trend (~2:30 left):** best version ({rule.replace('_', ' ')}, {t_left} left) wins "
                           f"{best['won']:.0%} but costs {best['avg_ask'] * 100:.0f}c; net {best['pnl_c']:+.1f}c: {v}.")
                if v.startswith("makes"):
                    edges.append("the late trend")
    if edges:
        out.append(f"- **Bottom line:** {', '.join(edges)} look profitable so far. Keep collecting data before trusting it or trading bigger.")
    else:
        out.append("- **Bottom line:** nothing has shown a real edge yet. Keep collecting data; don't trade bigger.")
    return out + [""]


LIVE_LEDGER = Path("data/live/ledger.sqlite")
HEARTBEAT_MAX_AGE_S = 180  # the bot writes one every minute


def live_status(path: Path | None, now_s: float | None = None) -> dict | None:
    """Real-money trades from the live bot's ledger, opened read-only (None if no live run yet)."""
    if path is None or not Path(path).exists():
        return None
    con = sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT ticker, outcome, result, filled_cc, avg_price_pp, fee_usd, pnl_usd, close_ts FROM settlements "
            "WHERE filled_cc > 0 ORDER BY close_ts").fetchall()
        keys = ("ticker", "outcome", "result", "filled_cc", "avg_price_pp", "fee_usd", "pnl_usd", "close_ts")
        settled = [dict(zip(keys, r, strict=True)) for r in rows]
        done = {t["ticker"] for t in settled}
        open_ = [{"ticker": t, "filled_cc": cc, "avg_price_pp": px, "fee_usd": fee}
                 for t, cc, px, fee in con.execute(
                     "SELECT ticker, SUM(filled_cc), MAX(avg_price_pp), SUM(CAST(fee_usd AS REAL)) FROM orders "
                     "WHERE filled_cc > 0 GROUP BY ticker").fetchall() if t not in done]
        st = con.execute("SELECT v FROM kv WHERE k = 'risk_state'").fetchone()
        beat = con.execute("SELECT v FROM kv WHERE k = 'heartbeat'").fetchone()
    except sqlite3.OperationalError:  # tables not created yet
        return {"settled": [], "open": [], "stopped": None, "bankroll": None, "running": False}
    finally:
        con.close()
    state = json.loads(st[0]) if st else {}
    stopped = state.get("killed_reason") or state.get("halted_reason") or ("daily loss limit" if state.get("day_halt")
                                                                          else None)
    now_s = datetime.now(tz=UTC).timestamp() if now_s is None else now_s
    running = bool(beat) and now_s - float(json.loads(beat[0])) <= HEARTBEAT_MAX_AGE_S
    return {"settled": settled, "open": open_, "stopped": stopped, "bankroll": state.get("bankroll"),
            "running": running}


def _live_summary(live: dict | None) -> list[str]:
    if live is None:
        return []
    now = "🟢 **RUNNING**" if live["running"] else "🔴 **NOT RUNNING**"
    return [f"- **Live bot:** {now}"] + _live_money(live)


def _live_money(live: dict) -> list[str]:
    s = live["settled"]
    if not s:
        extra = f", {len(live['open'])} waiting to settle" if live["open"] else ""
        return [f"- **Real money:** no settled trades yet{extra}."]
    wins = sum(t["result"] == t["outcome"] for t in s)
    total = sum(t["pnl_usd"] for t in s)
    stop = f" Stopped: {live['stopped']}." if live["stopped"] else ""
    return [f"- **Real money:** {len(s)} trades, {wins} won, {len(s) - wins} lost, total **${total:+.2f}**.{stop}"]


def _live_section(live: dict | None) -> list[str]:
    if live is None:
        return []
    out = ["## Real-money trades", ""]
    s, o = live["settled"], live["open"]
    total = sum(t["pnl_usd"] for t in s)
    wins = sum(t["result"] == t["outcome"] for t in s)
    if live["stopped"]:
        status = f"stopped ({live['stopped']})"
    else:
        status = "running, allowed to trade" if live["running"] else "not running"
    out += [f"- Settled trades: **{len(s)}** ({wins} won, {len(s) - wins} lost); total P&L **${total:+.2f}**",
            f"- Waiting to settle: {len(o)}; bot status: {status}", ""]
    if not s and not o:
        return out + ["No real trades yet. It uses the same rules as the paper bot, so expect a few per day.", ""]
    out += ["| Close (UTC) | Market | Side | Contracts | Price | Fee | Result | P&L |",
            "|---|---|---|---|---|---|---|---|"]
    for t in o:
        out.append(f"| open | {t['ticker']} | | {t['filled_cc'] / 100:g} | {t['avg_price_pp'] / 100:.1f}c | "
                   f"${float(t['fee_usd']):.2f} | pending | |")
    for t in reversed(s):
        out.append(f"| {datetime.fromtimestamp(t['close_ts'], tz=UTC):%m-%d %H:%M} | {t['ticker']} | {t['outcome']} | "
                   f"{t['filled_cc'] / 100:g} | {t['avg_price_pp'] / 100:.1f}c | ${float(t['fee_usd']):.2f} | "
                   f"{t['result']} | ${t['pnl_usd']:+.2f} |")
    return out + [""]


def build(ledger: Ledger, mode: str = "paper", trend_path: Path | None = TREND_STUDY,
          live_path: Path | None = LIVE_LEDGER) -> str:
    now = datetime.now(tz=UTC).strftime("%Y-%m-%d %H:%M UTC")
    # Only windows the model priced against a live market (a valid book gives a mid):
    # discovery also loads already-settled markets, and a dead feed leaves no mid.
    settled = ledger.query("SELECT COUNT(*), MIN(close_ts), MAX(close_ts) FROM settlements "
                           "WHERE ticker IN (SELECT DISTINCT ticker FROM model_snapshots WHERE mid IS NOT NULL)")[0]
    n_win, t0, t1 = settled
    span = (f"{datetime.fromtimestamp(t0, tz=UTC):%Y-%m-%d %H:%M} to {datetime.fromtimestamp(t1, tz=UTC):%Y-%m-%d %H:%M} UTC"
            if n_win else "none yet")
    out = [f"# Paper scorecard ({now})", "", f"Settled windows watched: **{n_win}** ({span})", ""]
    live = live_status(live_path)
    box = summary(ledger, mode, n_win, _load_trend(trend_path))
    out += box[:2] + _live_summary(live) + box[2:]
    out += _live_section(live)

    out += ["## 1. Model accuracy vs the market (lower Brier is better)", "",
            "| Seconds left | Snapshots | Brier model | Brier mid | Model better? |", "|---|---|---|---|---|"]
    table = score_table(calibration_rows(ledger))
    for b in table:
        better = "yes" if b["brier_model"] < b["brier_mid"] else "no"
        out.append(f"| {b['bucket']} | {b['n']} | {b['brier_model']:.4f} | {b['brier_mid']:.4f} | {better} |")
    if not table:
        out.append("| (no settled windows with model snapshots yet) | | | | |")
    out += ["", "Snapshots within a window are highly correlated: judge by the number of windows, not snapshots.", ""]

    ts = trades(ledger, mode)
    out += ["## 2. Paper trades (simulated fills at the real ask, real fees)", ""]
    if not ts:
        out += ["No paper trades yet. Entries need 15-90 s left, an 85-97c favorite and >= 2c model edge after fees,",
                "so many windows pass without a trade.", ""]
    else:
        pnl = np.array([t["pnl_usd"] for t in ts])
        n = np.array([t["filled_cc"] / 100 for t in ts])
        mean, se = clustered_mean(pnl, n)
        lo, hi = bootstrap_ci(pnl, n)
        wins = sum(t["result"] == t["outcome"] for t in ts)
        out += [
            f"- Trades: **{len(ts)}**, contracts: {n.sum():.0f}, wins: {wins}/{len(ts)} ({wins / len(ts):.1%})",
            f"- Net: **{mean * 100:+.2f} c/contract** (SE {se * 100:.2f}c, 90% CI {lo * 100:+.2f} to {hi * 100:+.2f}c)",
            f"- Total P&L: ${pnl.sum():+.2f}; max drawdown ${max_drawdown(pnl):.2f}; "
            f"longest losing streak {longest_losing_streak(pnl)}",
            "",
            "| Close (UTC) | Market | Side | Contracts | Avg price | Fee | Result | P&L |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for t in ts:
            out.append(f"| {datetime.fromtimestamp(t['close_ts'], tz=UTC):%m-%d %H:%M} | {t['ticker']} | {t['outcome']} | "
                       f"{t['filled_cc'] / 100:g} | {t['avg_price_pp'] / 100:.1f}c | ${float(t['fee_usd']):.2f} | "
                       f"{t['result']} | ${t['pnl_usd']:+.2f} |")
        out.append("")
    out += _what_if_section(ledger)
    out += _trend_section(trend_path)
    out += ["## How to read this", "",
            "- Exploratory paper run, not the pre-registered Gate 4: thresholds are the spec defaults and the",
            "  proxy error delta is a placeholder until notebook 01 measures it.",
            "- A 95c favorite that loses costs about 19 wins. Expect weeks (hundreds of trades) before the",
            "  confidence interval says anything; early results are mostly noise.", ""]
    return "\n".join(out)


def _inline(s: str) -> str:
    s = html.escape(s)
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)


def to_html(md: str, refresh_s: int = 60) -> str:
    """Render the scorecard markdown (headings, tables, bullets, text) as a self-refreshing page."""
    body: list[str] = []
    table: list[list[str]] = []
    in_list = False
    in_box = False

    def flush_table() -> None:
        if not table:
            return
        head, *rows = table
        body.append("<table><thead><tr>" + "".join(f"<th>{_inline(c)}</th>" for c in head) + "</tr></thead><tbody>")
        for r in rows:
            cls = ' class="win"' if "| yes |" in "|" + "|".join(r) + "|" else ""
            body.append(f"<tr{cls}>" + "".join(f"<td>{_inline(c)}</td>" for c in r) + "</tr>")
        body.append("</tbody></table>")
        table.clear()

    for line in md.splitlines():
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            if not all(set(c) <= {"-"} for c in cells):
                table.append(cells)
            continue
        flush_table()
        if line.startswith("- ") or (in_list and line.startswith("  ")):
            if not in_list:
                body.append("<ul>")
                in_list = True
            body.append(f"<li>{_inline(line[2:])}</li>" if line.startswith("- ") else _inline(line))
            continue
        if in_list:
            body.append("</ul>")
            in_list = False
        if line.startswith("## "):
            if in_box:
                body.append("</div>")
                in_box = False
            if line[3:] == "Summary":
                body.append('<div class="summary">')
                in_box = True
            body.append(f"<h2>{_inline(line[3:])}</h2>")
        elif line.startswith("# "):
            body.append(f"<h1>{_inline(line[2:])}</h1>")
        elif line.strip():
            body.append(f"<p>{_inline(line)}</p>")
    flush_table()
    if in_list:
        body.append("</ul>")
    if in_box:
        body.append("</div>")
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="refresh" content="{refresh_s}"><title>Paper Scorecard</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
:root{{--bg:#fbfbf9;--fg:#1d1d1b;--muted:#6b6b66;--line:#e4e3de;--head:#f1f0ec;--win:#eef6ee}}
@media (prefers-color-scheme: dark){{:root{{--bg:#191917;--fg:#ecebe6;--muted:#a3a29c;--line:#34332f;--head:#24231f;--win:#1f2a1f}}}}
body{{background:var(--bg);color:var(--fg);font:15px/1.5 -apple-system,system-ui,sans-serif;max-width:980px;margin:0 auto;padding:24px 16px}}
h1{{font-size:22px;margin:0 0 4px}} h2{{font-size:17px;margin:28px 0 8px}} p,li{{color:var(--fg)}}
table{{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums;font-size:14px;display:block;overflow-x:auto}}
th,td{{border-bottom:1px solid var(--line);padding:6px 10px;text-align:left;white-space:nowrap}}
th{{background:var(--head);font-weight:600}} tr.win td{{background:var(--win)}}
.note{{color:var(--muted);font-size:13px}}
.summary{{background:var(--head);border:1px solid var(--line);border-radius:10px;padding:2px 18px 6px;margin-top:16px}}
.summary h2{{margin-top:14px}} .summary li{{margin:4px 0}}
</style></head><body>
{chr(10).join(body)}
<p class="note">Refreshes every {refresh_s} s. Rewritten by the paper bot every minute.</p>
<script>
// If the page stops being rewritten (computer asleep or restarted), its statuses are old.
if (Date.now() / 1000 - {int(datetime.now(tz=UTC).timestamp())} > {HEARTBEAT_MAX_AGE_S}) {{
  document.body.insertAdjacentHTML("afterbegin",
    '<p class="summary">⚠️ <b>This page is out of date</b>, so the bot statuses below may be wrong. ' +
    'The paper bot is probably not running.</p>');
}}
</script>
</body></html>"""


def write_reports(ledger: Ledger, mode: str, out_dir: str | Path = "data/reports") -> Path:
    """Write scorecard.md and scorecard.html; returns the HTML path."""
    text = build(ledger, mode)
    d = Path(out_dir)
    d.mkdir(parents=True, exist_ok=True)
    (d / "scorecard.md").write_text(text)
    p = d / "scorecard.html"
    tmp = d / "scorecard.html.tmp"
    tmp.write_text(to_html(text))
    tmp.replace(p)  # atomic, so the browser never loads a half-written page
    return p


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ledger", default="data/paper/ledger.sqlite")
    ap.add_argument("--out", default="data/reports/scorecard.md")
    ap.add_argument("--mode", default="paper")
    a = ap.parse_args()
    led = Ledger(a.ledger, a.mode)
    page = write_reports(led, a.mode, Path(a.out).parent)
    print(build(led, a.mode))
    print(f"\n(saved to {a.out} and {page})")


if __name__ == "__main__":
    main()
