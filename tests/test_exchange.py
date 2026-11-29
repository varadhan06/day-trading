import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from bot.exchange import IntradayExchange
from bot.risk import IntradayRiskManager


class PaperStateTests(unittest.TestCase):
    def make_exchange(self, directory: str) -> IntradayExchange:
        exchange = object.__new__(IntradayExchange)
        exchange.paper = True
        exchange.PAPER_STATE = str(Path(directory) / "paper.json")
        exchange._paper = {
            "cash": 800.0,
            "positions": {"SBIN": {"qty": 2, "entry_price": 100.0}},
            "today_date": "2026-07-31",
        }
        exchange.get_ltp = Mock(return_value=110.0)
        exchange._log_order = Mock()
        return exchange

    def test_partial_sale_keeps_remainder_and_equity(self):
        with TemporaryDirectory() as directory:
            exchange = self.make_exchange(directory)
            result = exchange.sell("SBIN", 1)
            self.assertEqual(result["pnl"], 10)
            self.assertEqual(exchange._paper["positions"]["SBIN"]["qty"], 1)
            self.assertEqual(exchange._paper["cash"], 910)
            # Equity marks the remaining share at the current price (110), not entry (100).
            self.assertEqual(exchange.get_equity(), 1020)
            saved = json.loads(Path(exchange.PAPER_STATE).read_text())
            self.assertEqual(saved["positions"]["SBIN"]["qty"], 1)

    def test_rejects_duplicate_or_nonpositive_orders(self):
        with TemporaryDirectory() as directory:
            exchange = self.make_exchange(directory)
            self.assertEqual(exchange.buy("SBIN", 1)["status"], "REJECTED")
            self.assertEqual(exchange.buy("ICICIBANK", 0)["status"], "REJECTED")
            self.assertEqual(exchange.sell("SBIN", 0)["status"], "REJECTED")
            self.assertEqual(exchange._paper["cash"], 800)
            self.assertEqual(exchange._paper["positions"]["SBIN"]["qty"], 2)

    def test_corrupt_account_or_risk_state_fails_closed(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text("{")
            exchange = self.make_exchange(directory)
            exchange.PAPER_STATE = str(path)
            risk = object.__new__(IntradayRiskManager)
            risk.STATE_FILE = str(path)
            with self.assertRaises(json.JSONDecodeError):
                exchange._load_paper_state()
            with self.assertRaises(json.JSONDecodeError):
                risk._load_state()


class LiveFillTests(unittest.TestCase):
    """Live orders must report the broker's executed price, not the pre-trade LTP."""

    def make_live_exchange(self) -> IntradayExchange:
        exchange = object.__new__(IntradayExchange)
        exchange.paper = False
        exchange.log = Mock()
        exchange._orders = []
        exchange.FILL_POLL_ATTEMPTS = IntradayExchange.FILL_POLL_ATTEMPTS
        exchange.FILL_POLL_INTERVAL = 0  # no real sleeping in tests
        exchange._FILLED_STATES = IntradayExchange._FILLED_STATES
        exchange._DEAD_STATES = IntradayExchange._DEAD_STATES
        exchange.get_ltp = Mock(return_value=100.0)      # pre-trade quote
        exchange.resolve_symbol = Mock(side_effect=lambda s: s)
        exchange.api = Mock()
        return exchange

    def test_buy_uses_broker_average_price_not_ltp(self):
        exchange = self.make_live_exchange()
        exchange.api.place_order.return_value = {"Success": {"order_id": "OID1"}}
        # Broker filled 10 @ 101.25, not the 100.0 LTP seen before placing.
        exchange.api.get_order_detail.return_value = {"Success": [{
            "status": "Executed", "average_price": "101.25",
            "pending_quantity": "0", "cancelled_quantity": "0",
        }]}
        result = exchange.buy("SBIN", 10)
        self.assertEqual(result["status"], "FILLED")
        self.assertEqual(result["fill_price"], 101.25)
        self.assertEqual(result["qty"], 10)
        self.assertEqual(result["order_id"], "OID1")

    def test_buy_reports_partial_fill_quantity(self):
        exchange = self.make_live_exchange()
        exchange.api.place_order.return_value = {"Success": {"order_id": "OID2"}}
        # 4 of 10 filled, remaining 6 cancelled → terminal partial.
        exchange.api.get_order_detail.return_value = {"Success": [{
            "status": "Executed", "average_price": "100.50",
            "pending_quantity": "0", "cancelled_quantity": "6",
        }]}
        result = exchange.buy("SBIN", 10)
        self.assertEqual(result["status"], "FILLED")
        self.assertEqual(result["fill_price"], 100.50)
        self.assertEqual(result["qty"], 4)

    def test_buy_rejected_when_broker_rejects(self):
        exchange = self.make_live_exchange()
        exchange.api.place_order.return_value = {"Success": {"order_id": "OID3"}}
        exchange.api.get_order_detail.return_value = {"Success": [{
            "status": "Rejected", "average_price": "0",
            "pending_quantity": "10", "cancelled_quantity": "0",
        }]}
        result = exchange.buy("SBIN", 10)
        self.assertEqual(result["status"], "REJECTED")

    def test_buy_rejected_when_no_order_id(self):
        exchange = self.make_live_exchange()
        exchange.api.place_order.return_value = {"Error": "margin shortfall", "Success": None}
        result = exchange.buy("SBIN", 10)
        self.assertEqual(result["status"], "REJECTED")
        exchange.api.get_order_detail.assert_not_called()

    def test_sell_uses_broker_average_price(self):
        exchange = self.make_live_exchange()
        exchange.api.place_order.return_value = {"Success": {"order_id": "OID4"}}
        exchange.api.get_order_detail.return_value = {"Success": [{
            "status": "Executed", "average_price": "98.75",
            "pending_quantity": "0", "cancelled_quantity": "0",
        }]}
        result = exchange.sell("SBIN", 5)
        self.assertEqual(result["status"], "FILLED")
        self.assertEqual(result["fill_price"], 98.75)
        self.assertEqual(result["qty"], 5)


    def test_filled_status_without_price_is_not_accepted(self):
        """Status says Executed but avg_price not yet written → must not record a 0-price fill."""
        exchange = self.make_live_exchange()
        exchange.FILL_POLL_ATTEMPTS = 2
        exchange.api.place_order.return_value = {"Success": {"order_id": "OID5"}}
        # First poll: executed but price=0 (not terminal). Second poll: real price.
        exchange.api.get_order_detail.side_effect = [
            {"Success": [{"status": "Executed", "average_price": "0",
                          "pending_quantity": "0", "cancelled_quantity": "0"}]},
            {"Success": [{"status": "Executed", "average_price": "102.00",
                          "pending_quantity": "0", "cancelled_quantity": "0"}]},
        ]
        result = exchange.buy("SBIN", 10)
        self.assertEqual(result["status"], "FILLED")
        self.assertEqual(result["fill_price"], 102.00)

    def test_buy_timeout_cancels_residual_then_rejects(self):
        """A pending order that never fills must be cancelled before returning REJECTED."""
        exchange = self.make_live_exchange()
        exchange.FILL_POLL_ATTEMPTS = 2
        exchange.api.place_order.return_value = {"Success": {"order_id": "OID6"}}
        # Every poll shows the order still fully pending.
        exchange.api.get_order_detail.return_value = {"Success": [{
            "status": "Ordered", "average_price": "0",
            "pending_quantity": "10", "cancelled_quantity": "0",
        }]}
        exchange.api.cancel_order.return_value = {"Success": {"order_id": "OID6"}}
        result = exchange.buy("SBIN", 10)
        self.assertEqual(result["status"], "REJECTED")
        exchange.api.cancel_order.assert_called_once_with(exchange_code="NSE", order_id="OID6")

    def test_timeout_order_that_fills_during_cancel_is_reported(self):
        """If the residual fills right as we cancel, the fill must be surfaced, not dropped."""
        exchange = self.make_live_exchange()
        exchange.FILL_POLL_ATTEMPTS = 1
        exchange.api.place_order.return_value = {"Success": {"order_id": "OID7"}}
        # During polling: pending. After cancel: it actually filled.
        exchange.api.get_order_detail.side_effect = [
            {"Success": [{"status": "Ordered", "average_price": "0",
                          "pending_quantity": "10", "cancelled_quantity": "0"}]},
            {"Success": [{"status": "Executed", "average_price": "100.10",
                          "pending_quantity": "0", "cancelled_quantity": "0"}]},
        ]
        exchange.api.cancel_order.return_value = {"Success": {"order_id": "OID7"}}
        result = exchange.buy("SBIN", 10)
        self.assertEqual(result["status"], "FILLED")
        self.assertEqual(result["fill_price"], 100.10)
        self.assertEqual(result["qty"], 10)

    def test_cancel_failure_flags_desync_risk(self):
        """Cancel unconfirmed with qty still working → DESYNC_RISK, not a silent REJECTED."""
        exchange = self.make_live_exchange()
        exchange.FILL_POLL_ATTEMPTS = 1
        exchange.api.place_order.return_value = {"Success": {"order_id": "OID8"}}
        exchange.api.get_order_detail.return_value = {"Success": [{
            "status": "Ordered", "average_price": "0",
            "pending_quantity": "10", "cancelled_quantity": "0",
        }]}
        # Cancel request fails outright.
        exchange.api.cancel_order.side_effect = Exception("gateway timeout")
        # buy() maps DESYNC_RISK to REJECTED but must alert; sell() surfaces it directly.
        with patch("bot.exchange.alert") as notify:
            result = exchange.sell("SBIN", 10)
        self.assertEqual(result["status"], "DESYNC_RISK")
        notify.assert_called()


    def test_broker_positions_normalize_and_net(self):
        exchange = self.make_live_exchange()
        exchange._icici_to_nse = {"ICIBAN": "ICICIBANK"}
        exchange.icici_to_nse = lambda code: exchange._icici_to_nse.get(code, code)
        exchange.api.get_portfolio_positions.return_value = {"Success": [
            {"stock_code": "ICIBAN", "quantity": "10", "action": "Buy"},
            {"stock_code": "ICIBAN", "quantity": "4", "action": "Sell"},   # nets to 6
            {"stock_code": "SBIN", "quantity": "5", "action": "Buy"},
            {"stock_code": "LT", "quantity": "5", "action": "Sell"},       # net short → dropped
        ]}
        positions = exchange.get_broker_positions()
        self.assertEqual(positions, {"ICICIBANK": 6, "SBIN": 5})


if __name__ == "__main__":
    unittest.main()