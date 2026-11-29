import os
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from bot.store import TradeStore


def sample_trade(symbol="SBIN", pnl=10.0, date="2026-07-31") -> dict:
    return {
        "date": date, "symbol": symbol, "strategy": "MOMENTUM",
        "entry_price": 100.0, "exit_price": 100.0 + pnl / 10,
        "qty": 10, "pnl": pnl, "pnl_pct": pnl / 100, "reason": "target_hit",
        "entry_time": "2026-07-31T09:30:00+05:30",
        "exit_time": "2026-07-31T09:45:00+05:30", "holding_mins": 15,
    }


def sample_state(**over) -> dict:
    base = {
        "date": "2026-07-31", "mode": "PAPER", "equity": 100010.0,
        "starting_equity": 100000.0, "realized_pnl": 10.0, "pnl_pct": 0.01,
        "entries_today": 1, "max_daily_trades": 8, "consecutive_losses": 0,
        "halted": False, "halt_reason": None,
        "open_positions": [{"symbol": "LT", "qty": 5, "entry_price": 3500.0}],
        "tick_count": 42,
    }
    base.update(over)
    return base


class StoreTests(unittest.TestCase):
    def make_store(self, directory: str) -> TradeStore:
        return TradeStore(os.path.join(directory, "trading.db"))

    def test_schema_init_is_idempotent(self):
        with TemporaryDirectory() as d:
            path = os.path.join(d, "trading.db")
            TradeStore(path)
            TradeStore(path)  # second init must not error
            self.assertTrue(os.path.exists(path))

    def test_wal_mode_enabled(self):
        with TemporaryDirectory() as d:
            store = self.make_store(d)
            store.append_trade(sample_trade())  # force a write so WAL is created
            with sqlite3.connect(store.db_path) as conn:
                mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")

    def test_append_and_read_trades_newest_first(self):
        with TemporaryDirectory() as d:
            store = self.make_store(d)
            store.append_trade(sample_trade("SBIN", 10))
            store.append_trade(sample_trade("LT", -5))
            trades = store.get_trades("2026-07-31")
            self.assertEqual(len(trades), 2)
            self.assertEqual(trades[0]["symbol"], "LT")   # newest first
            self.assertEqual(trades[1]["symbol"], "SBIN")

    def test_trades_filtered_by_date(self):
        with TemporaryDirectory() as d:
            store = self.make_store(d)
            store.append_trade(sample_trade(date="2026-07-30"))
            store.append_trade(sample_trade(date="2026-07-31"))
            self.assertEqual(len(store.get_trades("2026-07-31")), 1)
            self.assertEqual(len(store.get_trades()), 2)  # no filter → all

    def test_upsert_live_state_replaces_single_row(self):
        with TemporaryDirectory() as d:
            store = self.make_store(d)
            store.upsert_live_state(sample_state(realized_pnl=10.0))
            store.upsert_live_state(sample_state(realized_pnl=25.0, halted=True,
                                                 halt_reason="daily_loss"))
            state = store.get_live_state()
            self.assertEqual(state["realized_pnl"], 25.0)
            self.assertTrue(state["halted"])
            self.assertEqual(state["halt_reason"], "daily_loss")
            # positions JSON round-trips to a list
            self.assertEqual(state["open_positions"][0]["symbol"], "LT")
            # only one row ever
            with sqlite3.connect(store.db_path) as conn:
                count = conn.execute("SELECT COUNT(*) FROM live_state").fetchone()[0]
            self.assertEqual(count, 1)

    def test_get_live_state_none_before_any_write(self):
        with TemporaryDirectory() as d:
            store = self.make_store(d)
            self.assertIsNone(store.get_live_state())

    def test_day_summary_aggregates(self):
        with TemporaryDirectory() as d:
            store = self.make_store(d)
            store.append_trade(sample_trade("SBIN", 30))
            store.append_trade(sample_trade("LT", -10))
            store.append_trade(sample_trade("ICICIBANK", 5))
            summary = store.day_summary("2026-07-31")
            self.assertEqual(summary["trades"], 3)
            self.assertEqual(summary["total_pnl"], 25.0)
            self.assertEqual(summary["wins"], 2)
            self.assertEqual(summary["losses"], 1)
            self.assertEqual(summary["best"], 30.0)
            self.assertEqual(summary["worst"], -10.0)

    def test_concurrent_reader_sees_committed_writes(self):
        """WAL: a separate read connection sees writes without locking."""
        with TemporaryDirectory() as d:
            store = self.make_store(d)
            store.append_trade(sample_trade("SBIN", 10))
            # A separate read connection sees the committed write (WAL, no lock).
            with sqlite3.connect(store.db_path) as reader:
                rows = reader.execute("SELECT symbol FROM trades").fetchall()
            self.assertEqual([r[0] for r in rows], ["SBIN"])


    def test_get_trade_dates_distinct_newest_first(self):
        with TemporaryDirectory() as d:
            store = self.make_store(d)
            store.append_trade(sample_trade(date="2026-07-30"))
            store.append_trade(sample_trade(date="2026-07-31"))
            store.append_trade(sample_trade(date="2026-07-31"))  # dup date
            self.assertEqual(store.get_trade_dates(), ["2026-07-31", "2026-07-30"])

    def test_get_trade_dates_empty(self):
        with TemporaryDirectory() as d:
            self.assertEqual(self.make_store(d).get_trade_dates(), [])


    def test_import_trades_is_idempotent(self):
        with TemporaryDirectory() as d:
            store = self.make_store(d)
            batch = [
                sample_trade("SBIN", 10, "2026-07-27"),
                sample_trade("LT", -5, "2026-07-28"),
            ]
            self.assertEqual(store.import_trades(batch), 2)   # 2 new
            self.assertEqual(store.import_trades(batch), 0)   # re-run inserts nothing
            self.assertEqual(len(store.get_trades()), 2)
            # A genuinely new trade on re-run is added; dupes still skipped.
            batch.append(sample_trade("ICICIBANK", 3, "2026-07-28"))
            self.assertEqual(store.import_trades(batch), 1)
            self.assertEqual(len(store.get_trades()), 3)
            self.assertEqual(store.get_trade_dates(), ["2026-07-28", "2026-07-27"])


if __name__ == "__main__":
    unittest.main()
