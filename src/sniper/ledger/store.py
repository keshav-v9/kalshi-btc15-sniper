"""SQLite (WAL) ledger: markets, model snapshots, decisions, orders, settlements,
write-ahead order intents and persisted risk state.

The ledger is the complete trade record (keep it for taxes). ``write`` is the
Engine's sink; rows are stored in typed columns plus the full row as JSON.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import orjson

SCHEMA = """
CREATE TABLE IF NOT EXISTS markets (ticker TEXT PRIMARY KEY, open_ts INT, close_ts INT, target_K REAL,
    result TEXT, settle_value TEXT);
CREATE TABLE IF NOT EXISTS model_snapshots (ticker TEXT, ts INT, secs_left REAL, mu REAL, sd REAL, p_up REAL,
    sigma REAL, yes_ask REAL, no_ask REAL, mid REAL, row TEXT, PRIMARY KEY (ticker, ts));
CREATE TABLE IF NOT EXISTS decisions (id INTEGER PRIMARY KEY AUTOINCREMENT, ticker TEXT, ts_ns INT, action TEXT,
    verdict TEXT, row TEXT);
CREATE TABLE IF NOT EXISTS intents (client_order_id TEXT PRIMARY KEY, ticker TEXT, ts_ns INT, outcome TEXT,
    count_cc INT, price_cap_pp INT, mode TEXT, row TEXT);
CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY AUTOINCREMENT, client_order_id TEXT, ticker TEXT,
    status TEXT, filled_cc INT, avg_price_pp INT, fee_usd TEXT, ack_latency_ms REAL, error TEXT, row TEXT);
CREATE TABLE IF NOT EXISTS settlements (ticker TEXT PRIMARY KEY, result TEXT, outcome TEXT, filled_cc INT,
    avg_price_pp INT, fee_usd TEXT, pnl_usd REAL, close_ts INT, mode TEXT, row TEXT);
CREATE TABLE IF NOT EXISTS proxy_index (ts_sec INT PRIMARY KEY, value REAL, n_venues INT, max_staleness_ms REAL);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ns INT, kind TEXT, detail TEXT);
"""


class Ledger:
    def __init__(self, path: str | Path, mode: str = "paper") -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self.mode = mode

    def close(self) -> None:
        self.db.close()

    @staticmethod
    def _j(row: dict) -> str:
        return orjson.dumps(row, default=str).decode()

    def write(self, table: str, row: dict[str, Any]) -> None:
        j = self._j(row)
        x = self.db.execute
        if table == "markets":
            x("INSERT INTO markets (ticker, open_ts, close_ts, target_K) VALUES (?,?,?,?) "
              "ON CONFLICT(ticker) DO UPDATE SET target_K=excluded.target_K",
              (row["ticker"], row["open_ts"], row["close_ts"], row["target_K"]))
        elif table == "model_snapshots":
            x("INSERT OR REPLACE INTO model_snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?)",
              (row["ticker"], row["ts"], row["secs_left"], row["mu"], row["sd"], row["p_up"], row["sigma"],
               row.get("yes_ask"), row.get("no_ask"), row.get("mid"), j))
        elif table == "decisions":
            x("INSERT INTO decisions (ticker, ts_ns, action, verdict, row) VALUES (?,?,?,?,?)",
              (row["ticker"], row["ts_ns"], row["action"], row.get("verdict"), j))
        elif table == "orders":
            x("INSERT INTO orders (client_order_id, ticker, status, filled_cc, avg_price_pp, fee_usd, ack_latency_ms,"
              " error, row) VALUES (?,?,?,?,?,?,?,?,?)",
              (row["client_order_id"], row["ticker"], row["status"], row["filled_cc"], row["avg_price_pp"],
               str(row["fee_usd"]), row.get("ack_latency_ms"), row.get("error"), j))
        elif table == "settlements":
            # Settlement is final: the first row wins. A restarted bot re-reads recently
            # settled markets with no position and must not overwrite a recorded trade.
            x("INSERT OR IGNORE INTO settlements VALUES (?,?,?,?,?,?,?,?,?,?)",
              (row["ticker"], row["result"], row.get("outcome"), row["filled_cc"], row["avg_price_pp"],
               row["fee_usd"], row["pnl_usd"], row["close_ts"], self.mode, j))
            x("UPDATE markets SET result=?, settle_value=? WHERE ticker=?",
              (row["result"], str(row.get("settle_value")), row["ticker"]))
        elif table == "proxy_index":
            x("INSERT OR REPLACE INTO proxy_index VALUES (?,?,?,?)",
              (row["ts_sec"], row["value"], row["n_venues"], row["max_staleness_ms"]))
        else:
            x("INSERT INTO events (ts_ns, kind, detail) VALUES (?,?,?)", (row.get("ts_ns", 0), table, j))

    def write_intent(self, coid: str, intent: Any, ts_ns: int) -> None:
        d = intent.__dict__
        self.db.execute(
            "INSERT INTO intents VALUES (?,?,?,?,?,?,?,?)",
            (coid, d["ticker"], ts_ns, d["outcome"], d["count_cc"], d["price_cap_pp"], self.mode, self._j(d)),
        )

    def event(self, ts_ns: int, kind: str, detail: Any) -> None:
        self.db.execute("INSERT INTO events (ts_ns, kind, detail) VALUES (?,?,?)", (ts_ns, kind, self._j({"d": detail})))

    def kv_get(self, k: str) -> Any:
        r = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return orjson.loads(r[0]) if r else None

    def kv_set(self, k: str, v: Any) -> None:
        self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (k, self._j(v)))

    def query(self, sql: str, params: tuple = ()) -> list[tuple]:
        return self.db.execute(sql, params).fetchall()
