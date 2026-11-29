"""
Intraday Strategies — Per-Symbol Instances + Completed Bars Only.

Fixes from review:
  - ORB is per-symbol (each stock has its own range and trigger flags)
  - Strategies only evaluate on completed 5-min bars (no repainting)
  - ORB signals only after 09:30 IST, using only the closed 09:15/09:20/09:25 bars
"""

import pandas as pd
import numpy as np
import ta
from datetime import datetime, time, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))


def now_ist() -> datetime:
    return datetime.now(IST)


def compute_vwap(df: pd.DataFrame) -> pd.Series:
    """Calculate Volume Weighted Average Price (intraday reset)."""
    typical_price = (df["high"] + df["low"] + df["close"]) / 3
    cumulative_tp_vol = (typical_price * df["volume"]).cumsum()
    cumulative_vol = df["volume"].cumsum()
    return cumulative_tp_vol / cumulative_vol


def get_completed_bars(df: pd.DataFrame, timeframe_minutes: int = 5) -> pd.DataFrame:
    """Return only bars whose close time has already passed."""
    if df.empty:
        return df
    current = now_ist().replace(tzinfo=None)
    # Bar is complete if its timestamp + timeframe is in the past
    bar_close_times = df.index + pd.Timedelta(minutes=timeframe_minutes)
    # Handle timezone-aware index
    if df.index.tz is not None:
        current = now_ist()
    mask = bar_close_times <= current
    return df[mask]


class ORBStrategy:
    """
    Opening Range Breakout — PER SYMBOL instance.

    Each stock gets its own range (high/low of 9:15-9:30) and trigger flags.
    Signals only fire AFTER 09:30 IST using the closed 09:15, 09:20, 09:25 bars.
    """

    def __init__(self, cfg: dict, symbol: str):
        self.symbol = symbol
        # Opening range = first `range_minutes` after the 09:15 open; breakouts
        # are taken for the following 60 minutes. Previously 09:30/10:30 were
        # hardcoded and `range_minutes` in config was ignored.
        range_minutes = int(cfg.get("range_minutes", 15))
        open_dt = datetime(2000, 1, 1, 9, 15)
        self.range_end = (open_dt + timedelta(minutes=range_minutes)).time()
        self.window_end = (open_dt + timedelta(minutes=range_minutes + 60)).time()
        self.buffer_pct = cfg.get("breakout_buffer_pct", 0.001)
        self.volume_mult = cfg.get("volume_multiplier", 1.5)
        self.stop_pct = cfg.get("stop_loss_pct", 0.005)
        self.target_pct = cfg.get("target_pct", 0.01)
        self.max_trades = cfg.get("max_trades_per_day", 2)
        self._trades_today = 0
        self._range_high: float = 0.0
        self._range_low: float = 0.0
        self._range_volume: float = 0.0
        self._range_set = False
        self._triggered_long = False

    def reset_day(self):
        self._trades_today = 0
        self._range_high = 0.0
        self._range_low = 0.0
        self._range_volume = 0.0
        self._range_set = False
        self._triggered_long = False

    def try_set_range(self, bars_today: pd.DataFrame) -> bool:
        """Set opening range from completed bars between 09:15-09:25 ONLY."""
        if self._range_set:
            return True
        if bars_today.empty:
            return False
        # Only allow once the opening range has closed
        if now_ist().time() < self.range_end:
            return False
        # Use bars strictly inside the opening range
        range_bars = bars_today[bars_today.index.time < self.range_end]
        if len(range_bars) < 2:
            return False

        self._range_high = float(range_bars["high"].max())
        self._range_low = float(range_bars["low"].min())
        self._range_volume = float(range_bars["volume"].mean())
        self._range_set = True
        return True

    def evaluate(self, price: float, volume: float) -> dict | None:
        """Evaluate breakout against THIS symbol's own range."""
        if not self._range_set or self._triggered_long:
            return None
        if self._trades_today >= self.max_trades:
            return None
        # Only within the breakout window (range_end .. range_end + 60 min)
        t = now_ist().time()
        if t < self.range_end or t > self.window_end:
            return None

        buffer = self._range_high * self.buffer_pct
        if price > self._range_high + buffer and volume > self._range_volume * self.volume_mult:
            self._triggered_long = True
            self._trades_today += 1
            stop = price * (1 - self.stop_pct)
            target = price * (1 + self.target_pct)
            return {
                "symbol": self.symbol, "action": "buy", "price": price,
                "stop": round(stop, 2), "target": round(target, 2),
                "stop_pct": self.stop_pct, "target_pct": self.target_pct,
                "strategy": "ORB_LONG",
                "reason": f"Breakout above {self._range_high:.2f}",
            }
        return None


class VWAPStrategy:
    """VWAP Mean Reversion — per symbol, completed bars only."""

    def __init__(self, cfg: dict, symbol: str):
        self.symbol = symbol
        self.deviation_pct = cfg.get("deviation_pct", 0.01)
        self.rsi_oversold = cfg.get("rsi_oversold", 30)
        self.stop_pct = cfg.get("stop_loss_pct", 0.005)
        self.target_pct = cfg.get("target_pct", 0.007)
        self.max_trades = cfg.get("max_trades_per_day", 3)
        self._trades_today = 0
        self._last_bar_count: int = -1

    def reset_day(self):
        self._trades_today = 0
        self._last_bar_count = -1

    def evaluate(self, bars_today: pd.DataFrame) -> dict | None:
        """Evaluate on completed bars only."""
        if self._trades_today >= self.max_trades:
            return None
        if len(bars_today) < 14:
            return None
        t = now_ist().time()
        if t < time(10, 0) or t > time(15, 0):
            return None
        # Prevent duplicate on same bar
        if len(bars_today) == self._last_bar_count:
            return None

        vwap = compute_vwap(bars_today).iloc[-1]
        price = float(bars_today["close"].iloc[-1])
        rsi = ta.momentum.rsi(bars_today["close"], window=14).iloc[-1]

        if vwap <= 0 or np.isnan(rsi):
            return None

        deviation = (price - vwap) / vwap
        if deviation < -self.deviation_pct and rsi < self.rsi_oversold:
            self._trades_today += 1
            self._last_bar_count = len(bars_today)
            stop = price * (1 - self.stop_pct)
            return {
                "symbol": self.symbol, "action": "buy", "price": price,
                "stop": round(stop, 2), "target": round(vwap, 2),
                "stop_pct": self.stop_pct, "target_pct": None,
                "strategy": "VWAP_LONG",
                "reason": f"Price {deviation*100:.2f}% below VWAP (₹{vwap:.2f}), RSI={rsi:.1f}",
            }
        return None


class MomentumStrategy:
    """Momentum Scalping — per symbol, completed bars only."""

    def __init__(self, cfg: dict, symbol: str):
        self.symbol = symbol
        self.ema_fast = cfg.get("ema_fast", 5)
        self.ema_slow = cfg.get("ema_slow", 13)
        self.rsi_period = cfg.get("rsi_period", 9)
        self.rsi_threshold = cfg.get("rsi_threshold", 55)
        self.volume_mult = cfg.get("volume_multiplier", 1.3)
        self.stop_pct = cfg.get("stop_loss_pct", 0.004)
        self.target_pct = cfg.get("target_pct", 0.008)
        self.trailing_pct = cfg.get("trailing_stop_pct", 0.003)
        self.max_trades = cfg.get("max_trades_per_day", 3)
        self._trades_today = 0
        self._last_bar_count: int = -1

    def reset_day(self):
        self._trades_today = 0
        self._last_bar_count = -1

    def evaluate(self, bars: pd.DataFrame) -> dict | None:
        """Evaluate on completed bars only."""
        if self._trades_today >= self.max_trades:
            return None
        if len(bars) < self.ema_slow + 5:
            return None
        t = now_ist().time()
        if t < time(9, 45) or t > time(15, 0):
            return None
        if len(bars) == self._last_bar_count:
            return None

        close = bars["close"]
        ema_fast = ta.trend.ema_indicator(close, window=self.ema_fast)
        ema_slow = ta.trend.ema_indicator(close, window=self.ema_slow)
        rsi = ta.momentum.rsi(close, window=self.rsi_period)
        vol_sma = bars["volume"].rolling(20).mean()

        if len(ema_fast) < 2 or np.isnan(ema_fast.iloc[-1]):
            return None

        cross_up = (
            ema_fast.iloc[-1] > ema_slow.iloc[-1] and
            ema_fast.iloc[-2] <= ema_slow.iloc[-2]
        )
        if not cross_up:
            return None

        current_rsi = rsi.iloc[-1]
        current_vol = bars["volume"].iloc[-1]
        avg_vol = vol_sma.iloc[-1] if not np.isnan(vol_sma.iloc[-1]) and vol_sma.iloc[-1] > 0 else 1

        if current_rsi > self.rsi_threshold and current_vol > avg_vol * self.volume_mult:
            self._trades_today += 1
            self._last_bar_count = len(bars)
            price = float(close.iloc[-1])
            stop = price * (1 - self.stop_pct)
            target = price * (1 + self.target_pct)
            return {
                "symbol": self.symbol, "action": "buy", "price": price,
                "stop": round(stop, 2), "target": round(target, 2),
                "stop_pct": self.stop_pct, "target_pct": self.target_pct,
                "strategy": "MOMENTUM",
                "reason": f"EMA cross + RSI={current_rsi:.1f} + vol={current_vol/avg_vol:.1f}x",
            }
        return None
