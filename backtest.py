"""
Intraday Backtest — Replays saved 5-min data through the SAME strategy classes
the live bot uses (bot/strategy.py: ORBStrategy / VWAPStrategy / MomentumStrategy).

Why this matters:
  Previously the backtest re-implemented ORB/VWAP/Momentum inline, so a green
  backtest did NOT validate the live signal path (the two had already diverged,
  e.g. the ORB volume baseline). This version instantiates the real strategy
  classes and feeds them the same inputs the live trader does, so the backtest
  exercises production signal logic.

How time is handled:
  The strategy classes gate on now_ist() (ORB 9:30-10:30, VWAP 10:00-15:00,
  Momentum 9:45-15:00, and ORB range-setting requires >= 09:30). During a
  backtest "now" is the timestamp of the bar being evaluated, not wall-clock.
  We patch strategy.now_ist for the duration of each bar step so the classes
  replay deterministically against historical data.

Usage:
  uv run backtest.py                     # backtest all watchlist stocks
  uv run backtest.py --download          # download 5-min data first (needs API)
  uv run backtest.py --symbol ICICIBANK  # backtest single stock

Execution model (unchanged, realistic):
  - Signal computed on completed bar (t), using the live strategy classes
  - Entry fills at next bar (t+1) open + slippage
  - Stops/targets checked intrabar using the bar high/low
  - Momentum trailing stop modelled with the live activation rule
    (arms at +trailing_activation_pct, trails trailing_stop_pct below the high)
  - Momentum sees the previous session's bars as indicator history (as live does)
  - Known remaining difference: live ORB compares the real-time LTP against the
    range; the backtest uses the completed bar's close
  - All positions closed at 15:20 (mandatory square-off)
  - Slippage and commission applied
"""

import argparse
import os
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone

import numpy as np
import pandas as pd
import yaml
from dotenv import load_dotenv

import bot.strategy as strategy
from bot.strategy import ORBStrategy, VWAPStrategy, MomentumStrategy

load_dotenv()

with open("config.yaml") as f:
    cfg = yaml.safe_load(f)

IST = timezone(timedelta(hours=5, minutes=30))
DATA_DIR = "logs/intraday_data"


def download_data():
    """Download 5-min data for all watchlist stocks."""
    from bot.exchange import IntradayExchange

    exchange = IntradayExchange()
    os.makedirs(DATA_DIR, exist_ok=True)

    symbols = cfg["trading"]["watchlist"]
    print(f"Downloading 5-min data for {len(symbols)} stocks (last 30 days)...")

    for sym in symbols:
        try:
            bars = exchange.get_intraday_bars(sym, "5Min", days_back=30)
            if bars.empty:
                print(f"  ❌ {sym}: no data")
                continue
            filepath = f"{DATA_DIR}/{sym.lower()}_5min.csv"
            bars.to_csv(filepath)
            print(f"  ✓ {sym}: {len(bars)} bars saved")
        except Exception as e:
            print(f"  ❌ {sym}: {str(e)[:50]}")

    print(f"\n✓ Data saved to {DATA_DIR}/")


@contextmanager
def _frozen_now(ts: pd.Timestamp):
    """
    Temporarily make strategy.now_ist() return the given bar timestamp.

    The strategy classes read their module-level now_ist(); overriding it lets
    them replay historical bars with their real time-window gates intact.
    """
    as_dt = ts.to_pydatetime()
    if as_dt.tzinfo is None:
        as_dt = as_dt.replace(tzinfo=IST)
    original = strategy.now_ist
    strategy.now_ist = lambda: as_dt
    try:
        yield
    finally:
        strategy.now_ist = original


def _calc_qty(cash: float, price: float, stop_pct: float, risk_cfg: dict) -> int:
    """Position size: risk-based, capped by allocation (mirrors IntradayRiskManager)."""
    if price <= 0 or stop_pct <= 0:
        return 0
    risk_amount = cash * risk_cfg["risk_per_trade_pct"]
    stop_dist = price * stop_pct
    size_risk = int(risk_amount / stop_dist)
    size_cap = int((cash * risk_cfg["max_position_pct"]) / price)
    return max(0, min(size_risk, size_cap))


def _trailing_level(position: dict, cfg: dict) -> float | None:
    """
    Active trailing-stop price for a MOMENTUM position, or None if not armed.
    Same rule as the live trader: arm once the high-water mark is
    `trailing_activation_pct` above entry, then trail `trailing_stop_pct` below
    the high, never below the hard stop.
    """
    if position.get("strategy") != "MOMENTUM":
        return None
    mom = cfg["momentum"]
    trail_pct = mom.get("trailing_stop_pct", 0) or 0
    if trail_pct <= 0:
        return None
    activation_pct = mom.get("trailing_activation_pct", mom.get("stop_loss_pct", 0.004))
    entry = position["entry_price"]
    highest = position.get("highest", entry)
    if highest < entry * (1 + activation_pct):
        return None
    trail = highest * (1 - trail_pct)
    return trail if trail > position["stop"] else None


def _signal_for_bar(symbol, strategies, completed, bars_today, cfg) -> dict | None:
    """
    Ask the live strategy classes for a signal, given all bars completed up to
    and including the signal bar. Mirrors IntradayTrader._evaluate_all ordering:
    ORB first, then VWAP, then Momentum; first non-None wins.
    """
    orb, vwap, mom = strategies
    signal = None

    # 1. ORB — set range from completed <09:30 bars, then evaluate on last bar.
    if orb is not None:
        orb.try_set_range(bars_today)
        if orb._range_set and not bars_today.empty:
            price = float(bars_today["close"].iloc[-1])
            vol = float(bars_today["volume"].iloc[-1])
            signal = orb.evaluate(price, vol)

    # 2. VWAP — completed intraday bars only.
    if signal is None and vwap is not None:
        if len(bars_today) >= 14:
            signal = vwap.evaluate(bars_today)

    # 3. Momentum — full completed frame.
    if signal is None and mom is not None:
        signal = mom.evaluate(completed)

    return signal


def backtest_symbol(symbol: str, cfg: dict, capital: float = 100_000,
                    commission_pct: float = 0.001, slippage_pct: float = 0.0005) -> dict:
    """
    Backtest one symbol on 5-min data using the production strategy classes.

    For each day:
      - Step bar by bar. On each completed bar t, freeze now_ist() to t and ask
        the real ORB/VWAP/Momentum instances for a signal.
      - If a signal fires and we are flat, enter at bar t+1 open (+slippage).
      - Check stop/target intrabar on every subsequent bar using high/low.
      - Force square-off at 15:20; close any remainder at EOD.
    """
    filepath = f"{DATA_DIR}/{symbol.lower()}_5min.csv"
    if not os.path.exists(filepath):
        return {"error": f"No data file: {filepath}"}

    df = pd.read_csv(filepath, index_col="datetime", parse_dates=True)
    if len(df) < 50:
        return {"error": "Not enough data"}

    start_date = datetime.fromisoformat(cfg["backtest"]["start_date"]).date()
    end_date = datetime.fromisoformat(cfg["backtest"]["end_date"]).date()
    # Keep one extra session before start_date purely as indicator history.
    df = df.between_time("09:15", "15:25")
    prior = sorted(d for d in set(df.index.date) if d < start_date)
    history_start = prior[-1] if prior else start_date
    df = df[(df.index.date >= history_start) & (df.index.date <= end_date)]

    risk_cfg = cfg["risk"]
    max_daily_loss_pct = risk_cfg["max_daily_loss_pct"]
    max_trades = risk_cfg["max_daily_trades"]

    cash = capital
    position = None  # {qty, entry_price, stop, target, strategy}
    trades = []
    equity_curve = []
    daily_dates = sorted(set(df.index.date))
    days_tested = 0

    # Live passes Momentum ~2 calendar days of bars (yesterday + today), so its
    # EMA/RSI/volume-SMA warm-up spans the previous session and it can fire from
    # 09:45. The backtest used to pass today's bars only, which blocked Momentum
    # until 10:45 and left the 20-bar volume average NaN (filter disabled). Feed
    # the previous session's bars as history so both see the same inputs.
    all_bars = df  # already date-filtered and between_time'd
    prev_day_bars = pd.DataFrame()

    for day in daily_dates:
        day_bars = all_bars[all_bars.index.date == day]
        history = prev_day_bars
        prev_day_bars = day_bars
        if day < start_date:
            continue  # history-only session, not traded
        if (len(day_bars) < 20 or day_bars.index[0].time() != time(9, 15) or
                day_bars.index[-1].time() < time(15, 20)):
            continue
        days_tested += 1

        # Fresh per-symbol strategy instances each day (matches live reset_day()).
        orb = ORBStrategy(cfg["orb"], symbol) if cfg["orb"]["enabled"] else None
        vwap = VWAPStrategy(cfg["vwap"], symbol) if cfg["vwap"]["enabled"] else None
        mom = MomentumStrategy(cfg["momentum"], symbol) if cfg["momentum"]["enabled"] else None
        strategies = (orb, vwap, mom)

        day_start_equity = cash
        entries_today = 0

        for i in range(1, len(day_bars)):
            bar = day_bars.iloc[i]
            bar_time = day_bars.index[i].time()
            price = bar["close"]
            open_price = bar["open"]
            high = bar["high"]
            low = bar["low"]

            # ── Square-off at 15:20 ──
            if bar_time >= time(15, 20):
                if position:
                    fill = open_price * (1 - slippage_pct)
                    pnl = (fill * (1 - commission_pct) -
                           position["entry_price"] * (1 + commission_pct)) * position["qty"]
                    cash += fill * position["qty"] * (1 - commission_pct)
                    trades.append({
                        "date": str(day), "symbol": symbol, "strategy": position["strategy"],
                        "entry": position["entry_price"], "exit": round(fill, 2),
                        "qty": position["qty"], "pnl": round(pnl, 2),
                        "reason": "square_off_3:20",
                    })
                    position = None
                equity_curve.append(cash)
                break

            # ── Signal from the live strategy classes, using completed bars t ──
            # "Completed up to and including the previous bar" = bars[:i], whose
            # last element closed before the current bar opened. We fill at the
            # current bar's open, preserving the next-bar-open execution model.
            can_enter = (
                position is None and entries_today < max_trades and
                bar_time < time(15, 0) and
                (day_start_equity <= 0 or
                 (day_start_equity - cash) / day_start_equity < max_daily_loss_pct)
            )
            if can_enter:
                completed = day_bars.iloc[:i]
                # Live evaluates a completed bar at wall-clock AFTER it closes.
                # The signal bar is index[i-1]; its close is +5min. Freezing
                # now_ist() to the OPEN would push window edges (09:30 / 10:30 /
                # 15:00) off by one bar, so use the close time.
                signal_ts = day_bars.index[i - 1] + pd.Timedelta(minutes=5)
                with_history = (pd.concat([history, completed]) if not history.empty
                                else completed)
                with _frozen_now(signal_ts):
                    signal = _signal_for_bar(symbol, strategies, with_history, completed, cfg)
                if signal:
                    stop_pct = signal.get("stop_pct") or (
                        abs(signal["price"] - signal["stop"]) / signal["price"])
                    fill = open_price * (1 + slippage_pct)
                    qty = _calc_qty(cash, fill, stop_pct, risk_cfg)
                    if qty > 0:
                        cash -= fill * qty * (1 + commission_pct)
                        # Anchor stop/target to the actual fill (matches the live
                        # trader). VWAP target_pct is None → keep its absolute
                        # reversion level.
                        stop_px = signal["stop"]
                        target_px = signal["target"]
                        if signal.get("stop_pct"):
                            stop_px = fill * (1 - signal["stop_pct"])
                        if signal.get("target_pct"):
                            target_px = fill * (1 + signal["target_pct"])
                        strat_name = signal["strategy"].replace("_LONG", "")
                        position = {
                            "qty": qty, "entry_price": fill,
                            "stop": stop_px, "target": target_px,
                            "strategy": strat_name,
                            "highest": fill,  # high-water mark for the trailing stop
                        }
                        entries_today += 1

            # ── Intrabar stop / target / trailing on the current bar ──
            if position:
                exit_price = None
                reason = None
                # Trailing level is computed from the high-water mark BEFORE this
                # bar (no look-ahead), mirroring IntradayTrader._trailing_stop_level.
                trail = _trailing_level(position, cfg)
                if low <= position["stop"]:
                    exit_price = min(open_price, position["stop"]) * (1 - slippage_pct)
                    reason = "stop_loss"
                elif trail is not None and low <= trail:
                    exit_price = min(open_price, trail) * (1 - slippage_pct)
                    reason = "trailing_stop"
                elif position["target"] > 0 and high >= position["target"]:
                    exit_price = position["target"] * (1 - slippage_pct)
                    reason = "target_hit"
                position["highest"] = max(position["highest"], high)

                if exit_price:
                    pnl = (exit_price * (1 - commission_pct) -
                           position["entry_price"] * (1 + commission_pct)) * position["qty"]
                    cash += exit_price * position["qty"] * (1 - commission_pct)
                    trades.append({
                        "date": str(day), "symbol": symbol, "strategy": position["strategy"],
                        "entry": position["entry_price"], "exit": round(exit_price, 2),
                        "qty": position["qty"], "pnl": round(pnl, 2),
                        "reason": reason,
                    })
                    position = None

            equity_curve.append(cash + (position["qty"] * price if position else 0))

        # End of day: force close any remaining position
        if position and len(day_bars) > 0:
            last_price = day_bars["close"].iloc[-1] * (1 - slippage_pct)
            pnl = (last_price * (1 - commission_pct) -
                   position["entry_price"] * (1 + commission_pct)) * position["qty"]
            cash += last_price * position["qty"] * (1 - commission_pct)
            trades.append({
                "date": str(day), "symbol": symbol, "strategy": position["strategy"],
                "entry": position["entry_price"], "exit": round(last_price, 2),
                "qty": position["qty"], "pnl": round(pnl, 2),
                "reason": "eod_close",
            })
            position = None
            equity_curve[-1] = cash

    # ── Results ──
    if not equity_curve:
        return {"error": "No equity curve generated"}

    final = equity_curve[-1]
    eq = pd.Series(equity_curve)
    returns = eq.pct_change().dropna()
    peak = eq.cummax()
    max_dd = ((eq - peak) / peak).min()

    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    avg_win = np.mean([t["pnl"] for t in wins]) if wins else 0
    avg_loss = abs(np.mean([t["pnl"] for t in losses])) if losses else 1
    sharpe = (returns.mean() / returns.std() * np.sqrt(252 * 75)) if returns.std() > 0 else 0
    gross_loss = abs(sum(t["pnl"] for t in losses))

    # Per-strategy breakdown
    strategy_stats = {}
    for strat in ["ORB", "VWAP", "MOMENTUM"]:
        strat_trades = [t for t in trades if t["strategy"] == strat]
        if strat_trades:
            strat_wins = [t for t in strat_trades if t["pnl"] > 0]
            strategy_stats[strat] = {
                "trades": len(strat_trades),
                "win_rate": round(len(strat_wins) / len(strat_trades) * 100, 1),
                "total_pnl": round(sum(t["pnl"] for t in strat_trades), 2),
            }

    return {
        "symbol": symbol,
        "days_tested": days_tested,
        "initial_capital": capital,
        "final_equity": round(final, 2),
        "return_pct": round((final - capital) / capital * 100, 2),
        "sharpe": round(sharpe, 3),
        "max_drawdown_pct": round(max_dd * 100, 2),
        "total_trades": len(trades),
        "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else 0,
        "avg_win": round(avg_win, 2),
        "avg_loss": round(avg_loss, 2),
        "profit_factor": round(sum(t["pnl"] for t in wins) / gross_loss, 2) if gross_loss else 0,
        "strategy_breakdown": strategy_stats,
        "trades": trades,
    }


def run_backtest(symbol: str = None):
    """Run backtest on one or all watchlist stocks."""
    symbols = [symbol] if symbol else cfg["trading"]["watchlist"]
    capital = cfg["backtest"]["initial_capital"]
    commission = cfg["backtest"]["commission_pct"]
    slippage = cfg["backtest"]["slippage_pct"]

    print(f"── Intraday Backtest ────────────────────────")
    print(f"Capital: ₹{capital:,} | Commission: {commission*100}% | Slippage: {slippage*100}%")
    print()

    all_results = []
    for sym in symbols:
        result = backtest_symbol(sym, cfg, capital, commission, slippage)
        if "error" in result:
            print(f"  ❌ {sym}: {result['error']}")
            continue

        all_results.append(result)
        print(f"  {sym}:")
        print(f"    Return: {result['return_pct']:+.2f}% | Sharpe: {result['sharpe']:.3f} | "
              f"MaxDD: {result['max_drawdown_pct']:.2f}%")
        print(f"    Trades: {result['total_trades']} | Win rate: {result['win_rate']:.1f}% | "
              f"PF: {result['profit_factor']:.2f}")
        for strat, stats in result.get("strategy_breakdown", {}).items():
            print(f"      {strat}: {stats['trades']} trades, "
                  f"WR={stats['win_rate']:.0f}%, P&L=₹{stats['total_pnl']:+,.2f}")
        print()

    if all_results:
        total_pnl = sum(r["return_pct"] for r in all_results)
        avg_sharpe = np.mean([r["sharpe"] for r in all_results])
        print(f"── Summary ──")
        print(f"  Avg return: {total_pnl/len(all_results):.2f}%")
        print(f"  Avg Sharpe: {avg_sharpe:.3f}")
        print(f"  Total trades: {sum(r['total_trades'] for r in all_results)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Intraday Backtest")
    parser.add_argument("--download", action="store_true", help="Download 5-min data (needs API)")
    parser.add_argument("--symbol", type=str, help="Backtest single symbol")
    args = parser.parse_args()

    if args.download:
        download_data()
    else:
        run_backtest(args.symbol)
