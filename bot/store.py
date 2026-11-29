"""
SQLite store — persists trades and a live-state snapshot for the dashboard.

Runs ALONGSIDE the existing JSON journal (logs/trade_journal.json), not instead
of it, so trading behavior is unchanged if the DB is unavailable. The bot writes
here; the read-only web dashboard reads here.

Concurrency: WAL mode (write-ahead logging) lets the web process read while the
bot process writes, without "database is locked" errors. Each call opens a
short-lived connection (safe across the bot's threads and the separate web
process); WAL persists on the database file so every connection benefits.
"""

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

IST = timezone(timedelta(hours=5, minutes=30))

DEFAULT_DB = "logs/trading.db"


class TradeStore:
    def __init__(self, db_path: str = DEFAULT_DB):
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    # ─── Connection ───────────────────────────────────────────────────────────

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        # WAL enables concurrent reader (web) + writer (bot). Persisted on the file.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_schema(self):
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS trades (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    date         TEXT,
                    symbol       TEXT,
                    strategy     TEXT,
                    entry_price  REAL,
                    exit_price   REAL,
                    qty          INTEGER,
                    pnl          REAL,
                    pnl_pct      REAL,
                    reason       TEXT,
                    entry_time   TEXT,
                    exit_time    TEXT,
                    holding_mins INTEGER
                )
                """
            )
            # Single-row snapshot of the current live state (id is always 1).
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS live_state (
                    id                  INTEGER PRIMARY KEY CHECK (id = 1),
                    date                TEXT,
                    mode                TEXT,
                    equity              REAL,
                    starting_equity     REAL,
                    realized_pnl        REAL,
                    pnl_pct             REAL,
                    entries_today       INTEGER,
                    max_daily_trades    INTEGER,
                    consecutive_losses  INTEGER,
                    halted              INTEGER,
                    halt_reason         TEXT,
                    open_positions      TEXT,
                    tick_count          INTEGER,
                    updated_at          TEXT
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_trades_date ON trades(date)"
            )

    # ─── Writes (bot) ───────────────────────────────────────────────────────────

    def append_trade(self, trade: dict):
        """Append one completed round-trip. Mirrors a trade_journal.json row."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO trades
                    (date, symbol, strategy, entry_price, exit_price, qty,
                     pnl, pnl_pct, reason, entry_time, exit_time, holding_mins)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trade.get("date"), trade.get("symbol"), trade.get("strategy"),
                    trade.get("entry_price"), trade.get("exit_price"), trade.get("qty"),
                    trade.get("pnl"), trade.get("pnl_pct"), trade.get("reason"),
                    trade.get("entry_time"), trade.get("exit_time"),
                    trade.get("holding_mins"),
                ),
            )

    def upsert_live_state(self, state: dict):
        """Replace the single live-state snapshot row."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO live_state
                    (id, date, mode, equity, starting_equity, realized_pnl, pnl_pct,
                     entries_today, max_daily_trades, consecutive_losses, halted,
                     halt_reason, open_positions, tick_count, updated_at)
                VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    date=excluded.date, mode=excluded.mode, equity=excluded.equity,
                    starting_equity=excluded.starting_equity,
                    realized_pnl=excluded.realized_pnl, pnl_pct=excluded.pnl_pct,
                    entries_today=excluded.entries_today,
                    max_daily_trades=excluded.max_daily_trades,
                    consecutive_losses=excluded.consecutive_losses,
                    halted=excluded.halted, halt_reason=excluded.halt_reason,
                    open_positions=excluded.open_positions,
                    tick_count=excluded.tick_count, updated_at=excluded.updated_at
                """,
                (
                    state.get("date"), state.get("mode"), state.get("equity"),
                    state.get("starting_equity"), state.get("realized_pnl"),
                    state.get("pnl_pct"), state.get("entries_today"),
                    state.get("max_daily_trades"), state.get("consecutive_losses"),
                    1 if state.get("halted") else 0, state.get("halt_reason"),
                    json.dumps(state.get("open_positions") or []),
                    state.get("tick_count"),
                    state.get("updated_at") or datetime.now(IST).isoformat(),
                ),
            )

    # ─── Reads (web) ──────────────────────────────────────────────────────────

    def get_live_state(self) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM live_state WHERE id = 1").fetchone()
        if row is None:
            return None
        state = dict(row)
        state["halted"] = bool(state["halted"])
        try:
            state["open_positions"] = json.loads(state["open_positions"] or "[]")
        except (json.JSONDecodeError, TypeError):
            state["open_positions"] = []
        return state

    def get_trades(self, date: str | None = None, limit: int = 200) -> list[dict]:
        """Return trades, newest first. Filter by date (YYYY-MM-DD) when given."""
        with self._connect() as conn:
            if date:
                rows = conn.execute(
                    "SELECT * FROM trades WHERE date = ? ORDER BY id DESC LIMIT ?",
                    (date, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
        return [dict(r) for r in rows]

    def import_trades(self, trades: list[dict]) -> int:
        """
        Idempotently import trades (e.g. backfilling trade_journal.json).

        Skips rows already present, keyed on (date, symbol, entry_time,
        exit_time), so running it repeatedly never duplicates. Returns the
        number of NEW rows inserted.
        """
        inserted = 0
        with self._connect() as conn:
            for t in trades:
                exists = conn.execute(
                    """
                    SELECT 1 FROM trades
                    WHERE date IS ? AND symbol IS ? AND entry_time IS ? AND exit_time IS ?
                    LIMIT 1
                    """,
                    (t.get("date"), t.get("symbol"),
                     t.get("entry_time"), t.get("exit_time")),
                ).fetchone()
                if exists:
                    continue
                conn.execute(
                    """
                    INSERT INTO trades
                        (date, symbol, strategy, entry_price, exit_price, qty,
                         pnl, pnl_pct, reason, entry_time, exit_time, holding_mins)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        t.get("date"), t.get("symbol"), t.get("strategy"),
                        t.get("entry_price"), t.get("exit_price"), t.get("qty"),
                        t.get("pnl"), t.get("pnl_pct"), t.get("reason"),
                        t.get("entry_time"), t.get("exit_time"), t.get("holding_mins"),
                    ),
                )
                inserted += 1
        return inserted

    def get_trade_dates(self) -> list[str]:
        """Distinct trading dates that have trades, newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT date FROM trades WHERE date IS NOT NULL "
                "ORDER BY date DESC"
            ).fetchall()
        return [r["date"] for r in rows]

    def day_summary(self, date: str) -> dict:
        """Aggregate P&L / win-loss for one day."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*)                              AS trades,
                    COALESCE(SUM(pnl), 0)                 AS total_pnl,
                    COALESCE(SUM(pnl > 0), 0)             AS wins,
                    COALESCE(SUM(pnl <= 0), 0)            AS losses,
                    COALESCE(MAX(pnl), 0)                 AS best,
                    COALESCE(MIN(pnl), 0)                 AS worst
                FROM trades WHERE date = ?
                """,
                (date,),
            ).fetchone()
        return dict(row) if row else {}
