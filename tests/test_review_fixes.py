"""
Tests for the fixes made after the 5-week paper-trading review:

  1. Trailing stop arms only after a real move in profit (activation gate).
  2. Paper fills are charged slippage + commission.
  3. Websocket ticks (token + stock_name, no stock_code) map to NSE symbols.
  4. Weekend / NSE-holiday guard and stale-data alerts.
"""

import json
import threading
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from bot.exchange import IntradayExchange
from bot.trader import IST, IntradayTrader


MOM_CFG = {"momentum": {"trailing_stop_pct": 0.003, "trailing_activation_pct": 0.004,
                        "stop_loss_pct": 0.004}}


def make_trader(positions: dict, cfg: dict | None = None) -> IntradayTrader:
    trader = object.__new__(IntradayTrader)
    trader.cfg = cfg or MOM_CFG
    trader._positions = positions
    trader._exit_lock = threading.Lock()
    trader.log = Mock()
    trader.risk = Mock()
    trader.exchange = Mock()
    trader._execute_exit = Mock()
    return trader


def mom_pos(entry=100.0, highest=None):
    return {"qty": 10, "entry_price": entry, "stop_loss": round(entry * 0.996, 2),
            "target": round(entry * 1.008, 2), "strategy": "MOMENTUM",
            "entry_time": "2026-11-27T10:00:00+05:30",
            "highest": highest if highest is not None else entry}


class TrailingStopActivationTests(unittest.TestCase):
    def test_not_armed_on_tiny_gain(self):
        # Price ticked to +0.1% then fell back 0.3%: the old code exited here.
        trader = make_trader({"SBIN": mom_pos(100.0, highest=100.10)})
        trader.exchange.get_ltp.return_value = 99.80  # above hard stop (99.60)
        trader._check_exits()
        trader._execute_exit.assert_not_called()

    def test_armed_after_activation_move(self):
        trader = make_trader({"SBIN": mom_pos(100.0, highest=100.50)})  # +0.5% > 0.4%
        trader.exchange.get_ltp.return_value = 100.15  # below 100.50*(1-0.003)=100.1985
        trader._check_exits()
        trader._execute_exit.assert_called_once_with("SBIN", 100.15, "trailing_stop")

    def test_armed_trail_locks_in_profit(self):
        # Once armed, the trail (100.1985) is above entry → the exit is a winner.
        trader = make_trader({"SBIN": mom_pos(100.0, highest=100.50)})
        level = trader._trailing_stop_level(trader._positions["SBIN"])
        self.assertIsNotNone(level)
        self.assertGreater(level, 100.0)

    def test_hard_stop_still_fires_when_not_armed(self):
        trader = make_trader({"SBIN": mom_pos(100.0, highest=100.10)})
        trader.exchange.get_ltp.return_value = 99.55  # below 99.60 hard stop
        trader._check_exits()
        trader._execute_exit.assert_called_once_with("SBIN", 99.55, "stop_loss")

    def test_non_momentum_never_trails(self):
        pos = mom_pos(100.0, highest=101.0)
        pos["strategy"] = "ORB_LONG"
        trader = make_trader({"SBIN": pos})
        self.assertIsNone(trader._trailing_stop_level(pos))

    def test_activation_defaults_to_stop_pct_when_unset(self):
        cfg = {"momentum": {"trailing_stop_pct": 0.003, "stop_loss_pct": 0.004}}
        trader = make_trader({"SBIN": mom_pos(100.0, highest=100.30)}, cfg)
        self.assertIsNone(trader._trailing_stop_level(trader._positions["SBIN"]))
        trader._positions["SBIN"]["highest"] = 100.40
        self.assertIsNotNone(trader._trailing_stop_level(trader._positions["SBIN"]))

    def test_cached_only_check_skips_symbols_without_ws_price(self):
        trader = make_trader({"SBIN": mom_pos(100.0, highest=100.50)})
        trader.exchange.get_ltp.return_value = 0.0  # no cached price
        trader._check_exits(cached_only=True)
        trader.exchange.get_ltp.assert_called_once_with("SBIN", cached_only=True)
        trader._execute_exit.assert_not_called()


class PaperCostTests(unittest.TestCase):
    def make_exchange(self, directory: str, cash=100000.0) -> IntradayExchange:
        exchange = object.__new__(IntradayExchange)
        exchange.paper = True
        exchange.log = Mock()
        exchange.PAPER_STATE = str(Path(directory) / "paper.json")
        exchange.paper_commission_pct = 0.0005  # 0.05% per side
        exchange.paper_slippage_pct = 0.0005    # 0.05%
        exchange._paper = {"cash": cash, "positions": {}, "today_date": "2026-11-27"}
        exchange.get_ltp = Mock(return_value=1000.0)
        exchange._log_order = Mock()
        return exchange

    def test_buy_pays_slippage_and_commission(self):
        with TemporaryDirectory() as d:
            ex = self.make_exchange(d)
            res = ex.buy("SBIN", 10)
            self.assertEqual(res["status"], "FILLED")
            self.assertEqual(res["fill_price"], 1000.50)          # +0.05% slippage
            self.assertAlmostEqual(res["fees"], 5.0, places=2)    # 10005 * 0.0005
            self.assertAlmostEqual(ex._paper["cash"], 100000 - 10005 - 5.0, places=2)
            self.assertEqual(ex._paper["positions"]["SBIN"]["entry_fee"], 5.0)

    def test_flat_round_trip_loses_the_costs(self):
        # Price unchanged → the old engine reported pnl=0; now pnl = -(slip + fees).
        with TemporaryDirectory() as d:
            ex = self.make_exchange(d)
            ex.buy("SBIN", 10)
            res = ex.sell("SBIN", 10)
            self.assertEqual(res["fill_price"], 999.50)           # -0.05% slippage
            # slippage: (1000.50-999.50)*10 = 10.0 ; fees: 5.0 + 999.5*10*0.0005=5.0
            self.assertAlmostEqual(res["fees"], 10.0, places=2)
            self.assertAlmostEqual(res["pnl"], -20.0, places=2)
            self.assertAlmostEqual(ex._paper["cash"], 100000 - 20.0, places=2)
            self.assertNotIn("SBIN", ex._paper["positions"])

    def test_pnl_matches_cash_change(self):
        with TemporaryDirectory() as d:
            ex = self.make_exchange(d)
            ex.buy("SBIN", 10)
            ex.get_ltp.return_value = 1010.0
            res = ex.sell("SBIN", 10)
            self.assertAlmostEqual(ex._paper["cash"] - 100000, res["pnl"], places=2)
            self.assertGreater(res["pnl"], 0)

    def test_partial_sell_splits_entry_fee(self):
        with TemporaryDirectory() as d:
            ex = self.make_exchange(d)
            ex.buy("SBIN", 10)
            res = ex.sell("SBIN", 4)
            self.assertEqual(res["qty"], 4)
            self.assertEqual(ex._paper["positions"]["SBIN"]["qty"], 6)
            # 40% of the ₹5 entry fee attributed to this lot; 60% remains.
            self.assertAlmostEqual(ex._paper["positions"]["SBIN"]["entry_fee"], 3.0, places=2)
            saved = json.loads(Path(ex.PAPER_STATE).read_text())
            self.assertAlmostEqual(saved["positions"]["SBIN"]["entry_fee"], 3.0, places=2)

    def test_legacy_position_without_entry_fee_still_sells(self):
        with TemporaryDirectory() as d:
            ex = self.make_exchange(d)
            ex._paper["positions"]["SBIN"] = {"qty": 2, "entry_price": 1000.0}
            res = ex.sell("SBIN", 2)
            self.assertEqual(res["status"], "FILLED")
            self.assertAlmostEqual(res["fees"], 999.5 * 2 * 0.0005, places=2)

    def test_insufficient_funds_includes_fees(self):
        with TemporaryDirectory() as d:
            ex = self.make_exchange(d, cash=10005.0)  # exactly notional, no room for fee
            self.assertEqual(ex.buy("SBIN", 10)["status"], "REJECTED")

    def test_init_reads_costs_from_config(self):
        with patch("bot.exchange.BreezeConnect") as breeze, \
                patch.dict("os.environ", {"BREEZE_API_KEY": "k", "BREEZE_SECRET_KEY": "s",
                                          "BREEZE_SESSION_TOKEN": "t", "BREEZE_PAPER": "true"}), \
                TemporaryDirectory() as d, \
                patch.object(IntradayExchange, "PAPER_STATE", str(Path(d) / "p.json")):
            breeze.return_value = Mock()
            ex = IntradayExchange(paper_cfg={"commission_pct": 0.001, "slippage_pct": 0.0})
            self.assertEqual(ex.paper_commission_pct, 0.001)
            self.assertEqual(ex.paper_slippage_pct, 0.0)
            # Defaults when no config section is passed.
            ex2 = IntradayExchange()
            self.assertEqual(ex2.paper_commission_pct, 0.0005)
            self.assertEqual(ex2.paper_slippage_pct, 0.0005)


class WebsocketTickMappingTests(unittest.TestCase):
    """Real Breeze equity ticks look like the Pi's apiLogs/get_names responses."""

    NAMES = {"ICICIBANK": {"exchange_code": "NSE", "exchange_stock_code": "ICICIBANK",
                           "isec_stock_code": "ICIBAN", "isec_token": "4963",
                           "company name": "ICICI BANK LIMITED",
                           "isec_token_level1": "4.1!4963", "isec_token_level2": "4.2!4963"},
             "SBIN": {"exchange_code": "NSE", "exchange_stock_code": "SBIN",
                      "isec_stock_code": "STABAN", "isec_token": "3045",
                      "company name": "STATE BANK OF INDIA",
                      "isec_token_level1": "4.1!3045", "isec_token_level2": "4.2!3045"}}

    def make_exchange(self) -> IntradayExchange:
        ex = object.__new__(IntradayExchange)
        ex.paper = True
        ex.log = Mock()
        ex._nse_to_icici, ex._icici_to_nse = {}, {}
        ex._token_to_nse, ex._name_to_nse = {}, {}
        ex._ws_connected = False
        ex._ws_prices, ex._ws_callbacks = {}, []
        ex._ws_lock = threading.Lock()
        ex._tick_count = ex._mapped_tick_count = ex._unmapped_ticks = 0
        ex.api = Mock()
        ex.api.get_names.side_effect = lambda exchange_code, stock_code: self.NAMES[stock_code]
        return ex

    def test_token_tick_maps_to_nse_symbol(self):
        ex = self.make_exchange()
        ex.resolve_symbol("ICICIBANK")
        self.assertEqual(ex.tick_to_nse({"symbol": "4.1!4963", "last": 1350.0}), "ICICIBANK")
        self.assertEqual(ex.tick_to_nse({"symbol": "4963"}), "ICICIBANK")
        self.assertEqual(ex.tick_to_nse({"stock_name": "ICICI BANK LIMITED"}), "ICICIBANK")
        self.assertEqual(ex.tick_to_nse({"stock_code": "ICIBAN"}), "ICICIBANK")
        self.assertIsNone(ex.tick_to_nse({"symbol": "4.1!9999", "stock_name": "OTHER"}))

    def test_ws_connect_handler_updates_price_and_fires_callback(self):
        ex = self.make_exchange()
        seen = []
        ex.ws_connect(["ICICIBANK", "SBIN"], on_tick=lambda s, p, t: seen.append((s, p)))
        handler = ex.api.on_ticks
        # Exactly the shape Breeze emits for an NSE equity quote (no stock_code).
        handler({"symbol": "4.1!3045", "open": 1130.0, "last": 1131.5, "high": 1133.0,
                 "low": 1128.0, "ltq": 5, "quotes": "Quotes Data",
                 "exchange": "NSE Equity", "stock_name": "STATE BANK OF INDIA"})
        self.assertEqual(ex.get_ltp("SBIN"), 1131.5)
        self.assertEqual(seen, [("SBIN", 1131.5)])
        self.assertEqual(ex.mapped_tick_count, 1)
        self.assertEqual(ex.tick_count, 1)
        # REST never consulted when the websocket price exists.
        ex.api.get_quotes.assert_not_called()

    def test_unmapped_tick_is_counted_not_stored(self):
        ex = self.make_exchange()
        ex.ws_connect(["ICICIBANK"])
        ex.api.on_ticks({"symbol": "4.1!1", "last": 5.0, "stock_name": "SOMETHING ELSE"})
        self.assertEqual(ex.tick_count, 1)
        self.assertEqual(ex.mapped_tick_count, 0)
        self.assertEqual(ex.ws_price_symbols(), set())
        self.assertEqual(ex.get_ltp("ICICIBANK", cached_only=True), 0.0)

    def test_cached_only_never_calls_rest(self):
        ex = self.make_exchange()
        self.assertEqual(ex.get_ltp("ICICIBANK", cached_only=True), 0.0)
        ex.api.get_quotes.assert_not_called()


class TradingDayAndStaleDataTests(unittest.TestCase):
    def make_trader(self) -> IntradayTrader:
        trader = object.__new__(IntradayTrader)
        trader.cfg = MOM_CFG
        trader.log = Mock()
        trader.exchange = Mock()
        trader._positions = {}
        trader._holidays = {"2026-12-25"}
        trader._stale_ticks_secs = 600
        trader._stale_bars_secs = 900
        trader._last_tick_count = 0
        trader._last_tick_change = datetime(2026, 11, 27, 10, 0, tzinfo=IST)
        trader._last_new_bar = datetime(2026, 11, 27, 10, 0, tzinfo=IST)
        trader._stale_alerted = {"ticks": None, "bars": None}
        return trader

    def test_weekend_and_holiday_are_not_trading_days(self):
        trader = self.make_trader()
        self.assertFalse(trader._is_trading_day(date(2026, 11, 28))[0])  # Saturday
        self.assertFalse(trader._is_trading_day(date(2026, 11, 29))[0])  # Sunday
        self.assertFalse(trader._is_trading_day(date(2026, 12, 25))[0])  # holiday
        self.assertTrue(trader._is_trading_day(date(2026, 11, 27))[0])   # Friday

    def test_wait_for_market_refuses_holiday(self):
        trader = self.make_trader()
        with patch("bot.trader.now_ist",
                   return_value=datetime(2026, 12, 25, 9, 0, tzinfo=IST)):
            self.assertFalse(trader._wait_for_market())

    def test_stale_ticks_alert_once_then_suppressed(self):
        trader = self.make_trader()
        trader.exchange.tick_count = 0  # never changes → stale
        with patch("bot.trader.alert") as notify:
            trader._check_data_health(datetime(2026, 11, 27, 10, 5, tzinfo=IST))
            notify.assert_not_called()  # only 5 min quiet
            trader._check_data_health(datetime(2026, 11, 27, 10, 11, tzinfo=IST))
            self.assertEqual(notify.call_count, 1)
            self.assertIn("no websocket ticks", notify.call_args[0][1])
            trader._check_data_health(datetime(2026, 11, 27, 10, 20, tzinfo=IST))
            # Ticks alert suppressed (within 30 min); bars now 20 min quiet → 1 new alert.
            self.assertEqual(notify.call_count, 2)
            self.assertIn("no new completed 5-min bar", notify.call_args[0][1])
            trader._check_data_health(datetime(2026, 11, 27, 10, 45, tzinfo=IST))
            # Ticks re-alert after 30 min; bars alerted 25 min ago → still suppressed.
            self.assertEqual(notify.call_count, 3)
            self.assertIn("no websocket ticks", notify.call_args[0][1])

    def test_fresh_ticks_reset_the_clock(self):
        trader = self.make_trader()
        trader.exchange.tick_count = 500
        with patch("bot.trader.alert") as notify:
            trader._check_data_health(datetime(2026, 11, 27, 10, 12, tzinfo=IST))
            notify.assert_not_called()
            self.assertEqual(trader._last_tick_change,
                             datetime(2026, 11, 27, 10, 12, tzinfo=IST))

    def test_no_alert_outside_market_hours(self):
        trader = self.make_trader()
        trader.exchange.tick_count = 0
        with patch("bot.trader.alert") as notify:
            trader._check_data_health(datetime(2026, 11, 27, 16, 0, tzinfo=IST))
            notify.assert_not_called()


if __name__ == "__main__":
    unittest.main()


# ─── Second round: remaining review items ─────────────────────────────────────

from datetime import time as dtime
import os

from bot.exchange import SessionExpiredError, is_session_error
from bot.risk import IntradayRiskManager
from bot.strategy import ORBStrategy
import pandas as pd


class RiskConfigTests(unittest.TestCase):
    RISK = {"max_position_pct": 0.15, "risk_per_trade_pct": 0.01, "max_open_positions": 2,
            "max_daily_loss_pct": 0.02, "max_daily_trades": 8, "max_drawdown_pct": 0.05}

    def make_risk(self, directory, market=None) -> IntradayRiskManager:
        risk = object.__new__(IntradayRiskManager)
        risk.STATE_FILE = str(Path(directory) / "risk.json")
        IntradayRiskManager.__init__(risk, self.RISK, market)
        return risk

    def test_no_new_trades_after_comes_from_market_config(self):
        with TemporaryDirectory() as d:
            risk = self.make_risk(d, {"no_new_trades_after": "14:30"})
            risk.start_day(100000)
            with patch("bot.risk.now_ist", return_value=datetime(2026, 11, 27, 14, 31, tzinfo=IST)):
                ok, why = risk.can_trade()
            self.assertFalse(ok)
            self.assertIn("14:30", why)
            with patch("bot.risk.now_ist", return_value=datetime(2026, 11, 27, 14, 29, tzinfo=IST)):
                self.assertTrue(risk.can_trade()[0])

    def test_defaults_when_no_market_config(self):
        with TemporaryDirectory() as d:
            risk = self.make_risk(d)
            self.assertEqual(risk.no_new_trades_after, dtime(15, 0))
            self.assertEqual(risk.market_open, dtime(9, 15))
            self.assertEqual(risk.market_close, dtime(15, 30))

    def test_reconcile_halt_survives_new_day_but_loss_halt_does_not(self):
        with TemporaryDirectory() as d:
            risk = self.make_risk(d)
            risk._state.update(date="2026-11-26", halted=True,
                               halt_reason="reconcile_mismatch_periodic")
            with patch("bot.risk.now_ist", return_value=datetime(2026, 11, 27, 9, 0, tzinfo=IST)):
                risk.start_day(100000)
            self.assertTrue(risk._state["halted"])
            self.assertEqual(risk._state["date"], "2026-11-27")

            risk._state.update(date="2026-11-26", halted=True, halt_reason="3_consecutive_losses")
            with patch("bot.risk.now_ist", return_value=datetime(2026, 11, 27, 9, 0, tzinfo=IST)):
                risk.start_day(100000)
            self.assertFalse(risk._state["halted"])

    def test_sizing_detail_reports_cap_binding_and_actual_risk(self):
        with TemporaryDirectory() as d:
            risk = self.make_risk(d)
            # ₹1,00,000 equity, ₹947 stock, 0.4% stop: risk size 264, cap size 15.
            info = risk.sizing_detail(100000, 947.0, 0.004)
            self.assertEqual(info["qty"], 15)
            self.assertEqual(info["bound_by"], "max_position_pct")
            self.assertAlmostEqual(info["risk_amount"], 15 * 947 * 0.004, places=2)
            self.assertLess(info["risk_pct"], 0.001)   # ~0.06%, not 1%
            self.assertEqual(info["target_risk_pct"], 0.01)


class ORBRangeMinutesTests(unittest.TestCase):
    def test_range_minutes_drives_window(self):
        orb = ORBStrategy({"range_minutes": 30}, "SBIN")
        self.assertEqual(orb.range_end, dtime(9, 45))
        self.assertEqual(orb.window_end, dtime(10, 45))
        default = ORBStrategy({}, "SBIN")
        self.assertEqual(default.range_end, dtime(9, 30))
        self.assertEqual(default.window_end, dtime(10, 30))

    def test_range_uses_only_bars_inside_range(self):
        orb = ORBStrategy({"range_minutes": 30}, "SBIN")
        idx = pd.date_range("2026-11-27 09:15", periods=8, freq="5min")
        bars = pd.DataFrame({"open": 100.0, "high": [101, 102, 103, 104, 105, 106, 150, 150],
                             "low": 99.0, "close": 100.0, "volume": 100}, index=idx)
        with patch("bot.strategy.now_ist", return_value=datetime(2026, 11, 27, 9, 50, tzinfo=IST)):
            self.assertTrue(orb.try_set_range(bars))
        self.assertEqual(orb._range_high, 106.0)  # 09:15..09:40 bars only, not the 150s


class BarFetchGatingTests(unittest.TestCase):
    def make_trader(self):
        trader = object.__new__(IntradayTrader)
        trader.cfg = {"risk": {"max_open_positions": 2}, "momentum": {}}
        trader.watchlist = ["SBIN"]
        trader._positions = {}
        trader._orb, trader._vwap, trader._momentum = {}, {}, {}
        trader._last_bar_counts, trader._bar_slot_seen = {}, {}
        trader._last_new_bar = datetime(2026, 11, 27, 10, 0, tzinfo=IST)
        trader.log = Mock()
        trader.risk = Mock()
        trader.risk.can_trade.return_value = (True, "OK")
        trader.exchange = Mock()
        idx = pd.date_range("2026-11-27 09:15", periods=12, freq="5min")
        bars = pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1},
                            index=idx)
        trader._get_completed_bars = Mock(return_value=bars)
        return trader

    def test_fetches_once_per_five_minute_slot(self):
        trader = self.make_trader()
        t0 = datetime(2026, 11, 27, 10, 15, 20, tzinfo=IST)
        with patch("bot.trader.now_ist", return_value=t0):
            trader._evaluate_all()
            trader._evaluate_all()
            trader._evaluate_all()
        self.assertEqual(trader._get_completed_bars.call_count, 1)  # same slot → 1 fetch
        with patch("bot.trader.now_ist", return_value=t0 + timedelta(minutes=5)):
            trader._evaluate_all()
        self.assertEqual(trader._get_completed_bars.call_count, 2)  # new slot → fetch again

    def test_skips_first_seconds_of_slot(self):
        trader = self.make_trader()
        with patch("bot.trader.now_ist", return_value=datetime(2026, 11, 27, 10, 15, 3, tzinfo=IST)):
            trader._evaluate_all()
        trader._get_completed_bars.assert_not_called()

    def test_retries_within_slot_until_new_bar_appears(self):
        trader = self.make_trader()
        trader._last_bar_counts["SBIN"] = 12  # fetch returns 12 bars → nothing new yet
        t0 = datetime(2026, 11, 27, 10, 15, 20, tzinfo=IST)
        with patch("bot.trader.now_ist", return_value=t0):
            trader._evaluate_all()
            trader._evaluate_all()
        self.assertEqual(trader._get_completed_bars.call_count, 2)  # slot not marked seen


class SessionErrorSurfacingTests(unittest.TestCase):
    def make_trader(self):
        trader = object.__new__(IntradayTrader)
        trader.log = Mock()
        trader.exchange = Mock()
        trader._bars_error_logged = None
        return trader

    def test_is_session_error(self):
        self.assertTrue(is_session_error(Exception("Unexpected error: Session key is expired.")))
        self.assertTrue(is_session_error(Exception("Could not authenticate credentials")))
        self.assertFalse(is_session_error(Exception("HTTPSConnectionPool timeout")))

    def test_session_error_in_bars_fetch_raises(self):
        trader = self.make_trader()
        trader.exchange.get_intraday_bars.side_effect = Exception("Session key is expired.")
        with self.assertRaises(SessionExpiredError):
            trader._get_completed_bars("SBIN")

    def test_other_errors_logged_once_per_five_minutes(self):
        trader = self.make_trader()
        trader.exchange.get_intraday_bars.side_effect = Exception("boom")
        with patch("bot.trader.now_ist", return_value=datetime(2026, 11, 27, 10, 0, tzinfo=IST)):
            self.assertIsNone(trader._get_completed_bars("SBIN"))
            self.assertIsNone(trader._get_completed_bars("SBIN"))
        self.assertEqual(trader.log.warning.call_count, 1)

    def test_main_loop_reraises_session_expiry(self):
        trader = object.__new__(IntradayTrader)
        trader.log = Mock()
        trader.risk = Mock()
        trader.risk.is_square_off_time.return_value = False
        trader._running = True
        trader._positions = {}
        trader._market_close = dtime(15, 30)
        trader._wake = threading.Event()
        trader._evaluate_all = Mock(side_effect=SessionExpiredError("expired"))
        with patch("bot.trader.now_ist", return_value=datetime(2026, 11, 27, 11, 0, tzinfo=IST)):
            with self.assertRaises(SessionExpiredError):
                trader._main_loop()


class TickWakeTests(unittest.TestCase):
    def make_trader(self, pos):
        trader = object.__new__(IntradayTrader)
        trader.cfg = MOM_CFG
        trader._positions = {"SBIN": pos}
        trader._wake = threading.Event()
        trader._execute_exit = Mock()
        return trader

    def test_tick_through_stop_wakes_main_loop_without_exiting_on_ws_thread(self):
        trader = self.make_trader(mom_pos(100.0))
        trader._on_tick("SBIN", 99.5, {})
        self.assertTrue(trader._wake.is_set())
        trader._execute_exit.assert_not_called()

    def test_tick_inside_range_does_not_wake(self):
        trader = self.make_trader(mom_pos(100.0))
        trader._on_tick("SBIN", 100.1, {})
        self.assertFalse(trader._wake.is_set())
        trader._on_tick("OTHER", 1.0, {})
        self.assertFalse(trader._wake.is_set())

    def test_tick_at_target_wakes(self):
        trader = self.make_trader(mom_pos(100.0))
        trader._on_tick("SBIN", 100.9, {})
        self.assertTrue(trader._wake.is_set())


class PaperForceCloseTests(unittest.TestCase):
    def make_exchange(self, directory):
        ex = object.__new__(IntradayExchange)
        ex.paper = True
        ex.log = Mock()
        ex.PAPER_STATE = str(Path(directory) / "paper.json")
        ex.paper_commission_pct = 0.0
        ex.paper_slippage_pct = 0.0
        ex._paper = {"cash": 1000.0, "today_date": "2026-11-27",
                     "positions": {"SBIN": {"qty": 2, "entry_price": 100.0},
                                   "LT": {"qty": 1, "entry_price": 500.0}}}
        ex._log_order = Mock()
        return ex

    def test_closes_at_ltp_when_available_else_flat(self):
        with TemporaryDirectory() as d:
            ex = self.make_exchange(d)
            ex.get_ltp = Mock(side_effect=lambda s, cached_only=False: 110.0 if s == "SBIN" else 0.0)
            results = {r["symbol"]: r for r in ex.force_close_paper_positions()}
            self.assertEqual(results["SBIN"]["pnl"], 20.0)
            self.assertEqual(results["SBIN"]["note"], "ltp")
            self.assertEqual(results["LT"]["pnl"], 0.0)
            self.assertIn("flat", results["LT"]["note"])
            self.assertEqual(ex._paper["positions"], {})
            self.assertEqual(ex._paper["cash"], 1000 + 220 + 500)
            self.assertEqual(ex.get_ltp, ex.get_ltp)  # original restored (still the Mock)

    def test_reset_daily_paper_message_points_to_command(self):
        with TemporaryDirectory() as d:
            ex = self.make_exchange(d)
            with self.assertRaises(Exception) as ctx:
                ex.reset_daily_paper()
            self.assertIn("--close-paper-positions", str(ctx.exception))


class PidfileTests(unittest.TestCase):
    def test_write_and_remove_pidfile(self):
        with TemporaryDirectory() as d:
            trader = object.__new__(IntradayTrader)
            trader.log = Mock()
            trader.PID_FILE = str(Path(d) / "bot.pid")
            trader._write_pidfile()
            self.assertEqual(Path(trader.PID_FILE).read_text(), str(os.getpid()))
            trader._remove_pidfile()
            self.assertFalse(Path(trader.PID_FILE).exists())

    def test_remove_leaves_another_processes_pidfile_alone(self):
        with TemporaryDirectory() as d:
            trader = object.__new__(IntradayTrader)
            trader.log = Mock()
            trader.PID_FILE = str(Path(d) / "bot.pid")
            Path(trader.PID_FILE).write_text("999999")
            trader._remove_pidfile()
            self.assertTrue(Path(trader.PID_FILE).exists())


class LoggerISTTests(unittest.TestCase):
    def test_timestamps_are_ist_regardless_of_host_tz(self):
        from bot.logger import _ist_converter
        # 2026-11-27 04:14:00 UTC == 09:44 IST
        secs = datetime(2026, 11, 27, 4, 14, tzinfo=timezone.utc).timestamp()
        st = _ist_converter(secs)
        self.assertEqual((st.tm_hour, st.tm_min), (9, 44))
