import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pandas as pd

import backtest


def sample_day(date: str, periods: int = 75) -> pd.DataFrame:
    index = pd.date_range(f"{date} 09:15", periods=periods, freq="5min")
    bars = pd.DataFrame({
        "open": 105.0, "high": 105.0, "low": 105.0,
        "close": 105.0, "volume": 100,
    }, index=index)
    bars.index.name = "datetime"
    bars.loc[f"{date} 09:15":f"{date} 09:25", ["open", "high", "low", "close"]] = 100.0
    bars.loc[f"{date} 09:30", ["open", "high", "low", "close", "volume"]] = [100, 103, 100, 103, 1000]
    return bars


class BacktestIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.cfg = deepcopy(backtest.cfg)
        self.cfg["momentum"]["enabled"] = False
        self.cfg["vwap"]["enabled"] = False

    def run_sample(self, *days: pd.DataFrame) -> dict:
        with TemporaryDirectory() as directory:
            pd.concat(days).to_csv(Path(directory) / "test_5min.csv")
            with patch.object(backtest, "DATA_DIR", directory):
                return backtest.backtest_symbol("TEST", self.cfg, commission_pct=0.001,
                                                slippage_pct=0)

    def test_signal_fills_at_next_open_with_entry_and_exit_fees(self):
        self.cfg["backtest"].update(start_date="2026-07-09", end_date="2026-07-09")
        result = self.run_sample(sample_day("2026-07-09"))

        self.assertNotIn("error", result)
        self.assertEqual(result["days_tested"], 1)
        self.assertEqual(len(result["trades"]), 1)
        trade = result["trades"][0]
        self.assertEqual(trade["strategy"], "ORB")
        self.assertEqual(trade["entry"], 105)
        self.assertEqual(trade["exit"], 105)
        self.assertEqual(trade["qty"], 142)
        self.assertEqual(trade["pnl"], -29.82)
        self.assertEqual(result["final_equity"], 99970.18)

    def test_skips_incomplete_and_out_of_range_sessions(self):
        self.cfg["backtest"].update(start_date="2026-07-09", end_date="2026-07-10")
        result = self.run_sample(sample_day("2026-07-09"),
                                 sample_day("2026-07-10", periods=59),
                                 sample_day("2026-07-27"))

        self.assertNotIn("error", result)
        self.assertEqual(result["days_tested"], 1)
        self.assertEqual(len(result["trades"]), 1)


    def test_drives_real_strategy_classes(self):
        """The backtest must call bot.strategy.ORBStrategy.evaluate, not inline logic."""
        self.cfg["backtest"].update(start_date="2026-07-09", end_date="2026-07-09")
        with patch("bot.strategy.ORBStrategy.evaluate", autospec=True,
                   return_value=None) as orb_eval:
            self.run_sample(sample_day("2026-07-09"))
        self.assertTrue(orb_eval.called,
                        "backtest did not invoke the production ORBStrategy.evaluate")

    def test_stop_and_target_anchor_to_fill_price(self):
        """
        ORB fires on the 09:30 spike bar (close 103) but fills next bar at 105.
        Target must anchor to the fill (105 * 1.01), not the signal price (103),
        otherwise the position would exit instantly below entry.
        """
        self.cfg["backtest"].update(start_date="2026-07-09", end_date="2026-07-09")
        result = self.run_sample(sample_day("2026-07-09"))
        self.assertEqual(len(result["trades"]), 1)
        trade = result["trades"][0]
        self.assertEqual(trade["strategy"], "ORB")
        self.assertEqual(trade["entry"], 105)
        # Flat 105 bars never reach the fill-anchored target/stop → square-off exit.
        self.assertEqual(trade["reason"], "square_off_3:20")
        self.assertEqual(trade["exit"], 105)


    def test_frozen_now_uses_bar_close_not_open(self):
        """
        The strategy classes must be evaluated with now_ist() == the signal
        bar's CLOSE time. A 09:25 bar (covering 09:25-09:30) is evaluated at
        09:30; using the open (09:25) would push ORB/VWAP/Momentum window edges
        off by one bar versus the live trader.
        """
        self.cfg["backtest"].update(start_date="2026-07-09", end_date="2026-07-09")
        seen_times = []
        real_signal_for_bar = backtest._signal_for_bar

        def spy(symbol, strategies, completed, bars_today, cfg):
            seen_times.append(backtest.strategy.now_ist().strftime("%H:%M"))
            return real_signal_for_bar(symbol, strategies, completed, bars_today, cfg)

        with patch.object(backtest, "_signal_for_bar", side_effect=spy):
            self.run_sample(sample_day("2026-07-09"))

        # First evaluated bar is the 09:15 bar (index 0), whose close is 09:20.
        # No evaluation should ever report a 09:15 "now" (that would be open-time).
        self.assertIn("09:20", seen_times)
        self.assertNotIn("09:15", seen_times)


if __name__ == "__main__":
    unittest.main()