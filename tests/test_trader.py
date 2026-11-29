import json
import threading
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from bot.trader import IST, IntradayTrader


class TraderSafetyTests(unittest.TestCase):
    def test_simultaneous_exits_sell_once(self):
        trader = object.__new__(IntradayTrader)
        trader._exit_lock = threading.Lock()
        trader._positions = {"SBIN": {
            "qty": 1, "entry_price": 100, "strategy": "MOMENTUM",
            "entry_time": "2026-07-31T09:15:00+05:30",
        }}
        trader._journal = []
        trader._save_journal = Mock()
        trader._holding_minutes = Mock(return_value=5)
        trader.risk = Mock()
        trader.log = Mock()
        trader.exchange = Mock()
        entered = threading.Event()
        release = threading.Event()
        errors = []

        def sell(symbol, qty):
            entered.set()
            release.wait(1)
            return {"status": "FILLED", "fill_price": 101, "pnl": 1}

        def exit_position():
            try:
                trader._execute_exit("SBIN", 101, "stop_loss")
            except Exception as error:
                errors.append(error)

        trader.exchange.sell.side_effect = sell
        first = threading.Thread(target=exit_position)
        second = threading.Thread(target=exit_position)
        with patch("bot.trader.alert"):
            first.start()
            self.assertTrue(entered.wait(1))
            second.start()
            second.join(timeout=0.1)
            release.set()
            first.join(timeout=1)
            second.join(timeout=1)

        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(errors, [])
        trader.exchange.sell.assert_called_once_with("SBIN", 1)
        trader.risk.record_exit.assert_called_once_with(1)
        self.assertEqual(len(trader._journal), 1)

    def test_square_off_retries_until_positions_close(self):
        trader = object.__new__(IntradayTrader)
        trader.log = Mock()
        trader.risk = Mock()
        trader._running = True
        trader._market_close = datetime(2026, 7, 9, 15, 30).time()
        trader._wake = threading.Event()
        trader._positions = {"SBIN": {"entry_price": 100}}
        attempts = []

        def square_off(reason):
            attempts.append(reason)
            if len(attempts) == 2:
                trader._positions.clear()

        trader._square_off_all = Mock(side_effect=square_off)
        with patch("bot.trader.now_ist", return_value=datetime(2026, 7, 9, 15, 20, tzinfo=IST)):
            with patch("bot.trader.time_module.sleep"):
                trader._main_loop()
        self.assertEqual(attempts, ["mandatory_3:20pm"] * 2)
        self.assertEqual(trader._positions, {})

    def test_shutdown_warns_if_positions_remain(self):
        trader = object.__new__(IntradayTrader)
        trader._positions = {"SBIN": {"entry_price": 100}}
        trader._square_off_all = Mock()
        trader.exchange = Mock()
        trader._print_summary = Mock()
        trader.log = Mock()
        with patch("bot.trader.alert") as notify:
            trader._shutdown()
        notify.assert_called_once()

    def test_failed_journal_write_preserves_old_file(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "journal.json"
            path.write_text('[{"symbol": "old"}]')
            trader = object.__new__(IntradayTrader)
            trader.JOURNAL_FILE = str(path)
            trader._journal = [{"symbol": "new"}]
            with patch("bot.trader.json.dump", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    trader._save_journal()
            self.assertEqual(json.loads(path.read_text()), [{"symbol": "old"}])

    def test_journal_preserves_history_and_rejects_corruption(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "journal.json"
            trader = object.__new__(IntradayTrader)
            trader.JOURNAL_FILE = str(path)
            trader._journal = [{"id": number} for number in range(501)]
            trader._save_journal()
            self.assertEqual(len(json.loads(path.read_text())), 501)
            path.write_text("{")
            with self.assertRaises(json.JSONDecodeError):
                trader._load_journal()


class ReconciliationTests(unittest.TestCase):
    def make_trader(self, bot_positions: dict) -> IntradayTrader:
        trader = object.__new__(IntradayTrader)
        trader._positions = bot_positions
        trader.log = Mock()
        trader.risk = Mock()
        trader.exchange = Mock()
        return trader

    def test_agreement_does_not_halt(self):
        trader = self.make_trader({"SBIN": {"qty": 10}})
        trader.exchange.get_broker_positions.return_value = {"SBIN": 10}
        with patch("bot.trader.alert") as notify:
            ok = trader.reconcile_positions("periodic")
        self.assertTrue(ok)
        trader.risk._halt.assert_not_called()
        notify.assert_not_called()

    def test_orphan_broker_position_halts(self):
        # Broker holds something the bot doesn't know about (e.g. a fill that
        # landed during a cancel). Must halt.
        trader = self.make_trader({})
        trader.exchange.get_broker_positions.return_value = {"SBIN": 10}
        with patch("bot.trader.alert") as notify:
            ok = trader.reconcile_positions("startup")
        self.assertFalse(ok)
        trader.risk._halt.assert_called_once()
        notify.assert_called_once()

    def test_phantom_bot_position_halts(self):
        # Bot thinks it holds something the broker doesn't. Must halt.
        trader = self.make_trader({"SBIN": {"qty": 10}})
        trader.exchange.get_broker_positions.return_value = {}
        with patch("bot.trader.alert"):
            ok = trader.reconcile_positions("periodic")
        self.assertFalse(ok)
        trader.risk._halt.assert_called_once()

    def test_qty_mismatch_halts(self):
        trader = self.make_trader({"SBIN": {"qty": 10}})
        trader.exchange.get_broker_positions.return_value = {"SBIN": 4}
        with patch("bot.trader.alert"):
            ok = trader.reconcile_positions("periodic")
        self.assertFalse(ok)
        trader.risk._halt.assert_called_once()

    def test_transient_read_error_does_not_false_halt(self):
        trader = self.make_trader({"SBIN": {"qty": 10}})
        trader.exchange.get_broker_positions.side_effect = Exception("api timeout")
        with patch("bot.trader.alert") as notify:
            ok = trader.reconcile_positions("periodic")
        self.assertTrue(ok)  # can't verify, but don't halt on a transient error
        trader.risk._halt.assert_not_called()
        notify.assert_not_called()


    def test_buy_desync_triggers_immediate_reconcile(self):
        trader = object.__new__(IntradayTrader)
        trader._positions = {}
        trader.log = Mock()
        trader.risk = Mock()
        trader.risk.sizing_detail.return_value = {
            "qty": 10, "bound_by": "risk_per_trade_pct", "risk_amount": 50.0,
            "risk_pct": 0.0005, "target_risk_pct": 0.01}
        trader.exchange = Mock()
        trader.exchange.get_equity.return_value = 100000
        trader.exchange.buy.return_value = {"status": "DESYNC_RISK", "order_id": "X"}
        trader.reconcile_positions = Mock()
        signal = {"symbol": "SBIN", "price": 100.0, "stop": 99.5, "target": 101.0,
                  "strategy": "MOMENTUM"}
        with patch("bot.trader.alert"):
            trader._execute_entry(signal)
        trader.reconcile_positions.assert_called_once_with("post_buy_desync")
        self.assertNotIn("SBIN", trader._positions)  # no phantom position recorded

    def test_exit_desync_triggers_immediate_reconcile_and_keeps_position(self):
        trader = object.__new__(IntradayTrader)
        trader._exit_lock = threading.Lock()
        trader._positions = {"SBIN": {"qty": 10, "entry_price": 100, "strategy": "MOMENTUM",
                                      "entry_time": "2026-07-31T09:15:00+05:30"}}
        trader.log = Mock()
        trader.risk = Mock()
        trader.exchange = Mock()
        trader.exchange.sell.return_value = {"status": "DESYNC_RISK", "order_id": "Y"}
        trader.reconcile_positions = Mock()
        with patch("bot.trader.alert"):
            trader._execute_exit("SBIN", 101, "stop_loss")
        trader.reconcile_positions.assert_called_once_with("post_exit_desync")
        self.assertIn("SBIN", trader._positions)  # position retained, not dropped
        self.assertTrue(trader._positions["SBIN"].get("desync"))


if __name__ == "__main__":
    unittest.main()