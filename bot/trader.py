"""
Intraday Trader — Core execution engine (fixed).

Fixes from review:
  - Per-symbol strategy instances (ORB/VWAP/Momentum per stock)
  - Only evaluates on completed 5-min bars (no repainting)
  - Websocket stop callback uses NSE symbols (matches positions)
  - Timezone-safe: all time comparisons in IST
  - Trade counter only increments on entries
  - P&L correctly tracked
"""

import json
import os
import threading
import time as time_module
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

import pandas as pd

from bot.exchange import IntradayExchange, SessionExpiredError, ExchangeError, is_session_error
from bot.strategy import ORBStrategy, VWAPStrategy, MomentumStrategy, get_completed_bars
from bot.risk import IntradayRiskManager
from bot.logger import get_logger, alert
from bot.store import TradeStore

IST = timezone(timedelta(hours=5, minutes=30))


def now_ist() -> datetime:
    return datetime.now(IST)


class IntradayTrader:
    JOURNAL_FILE = "logs/trade_journal.json"

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.watchlist = cfg["trading"]["watchlist"]
        # Paper fills are charged commission + slippage from the `paper` section
        # (falls back to the backtest assumptions so the two stay comparable).
        self.exchange = IntradayExchange(paper_cfg=cfg.get("paper") or cfg.get("backtest"))
        market_cfg = cfg.get("market", {})
        self.risk = IntradayRiskManager(cfg["risk"], market_cfg)
        self.log = get_logger()
        self._market_open: time = self.risk.market_open
        self._market_close: time = self.risk.market_close
        self._holidays: set[str] = set(str(d) for d in (market_cfg.get("holidays") or []))
        self._stale_ticks_secs = int(market_cfg.get("stale_ticks_alert_minutes", 10)) * 60
        self._stale_bars_secs = int(market_cfg.get("stale_bars_alert_minutes", 15)) * 60

        # Per-symbol strategy instances
        self._orb: dict[str, ORBStrategy] = {}
        self._vwap: dict[str, VWAPStrategy] = {}
        self._momentum: dict[str, MomentumStrategy] = {}

        for sym in self.watchlist:
            if cfg["orb"]["enabled"]:
                self._orb[sym] = ORBStrategy(cfg["orb"], sym)
            if cfg["vwap"]["enabled"]:
                self._vwap[sym] = VWAPStrategy(cfg["vwap"], sym)
            if cfg["momentum"]["enabled"]:
                self._momentum[sym] = MomentumStrategy(cfg["momentum"], sym)

        # Positions keyed by NSE symbol
        self._positions: dict[str, dict] = {}
        self._exit_lock = threading.Lock()
        self._journal: list = self._load_journal()
        self._running = False
        self._last_bar_counts: dict[str, int] = {}  # track last evaluated bar count per symbol
        # Bar-fetch gating: the 5-min slot (minutes since midnight // 5) for
        # which each symbol's newest completed bar has already been seen. The
        # REST fetch is skipped until the clock enters a new slot, which cuts
        # historical-data calls from one per symbol every 30s to one per bar.
        self._bar_slot_seen: dict[str, int] = {}
        self._bars_error_logged: datetime | None = None
        # Set by the websocket thread when a held symbol ticks through its stop;
        # the main loop wakes immediately and runs the (cached-only) exit check
        # on its own thread, so no broker call ever runs on the websocket thread.
        self._wake = threading.Event()
        # Data-health tracking (see _check_data_health)
        self._last_tick_count = 0
        self._last_tick_change = now_ist()
        self._last_new_bar = now_ist()
        self._stale_alerted: dict[str, datetime | None] = {"ticks": None, "bars": None}

        # SQLite store for the live dashboard (runs alongside the JSON journal).
        # Optional: if it can't initialise, trading continues without it.
        try:
            self._store: TradeStore | None = TradeStore()
        except Exception as e:
            self._store = None
            self.log.warning(f"Trade store unavailable (dashboard disabled): {e}")

    # ─── Main Loop ────────────────────────────────────────────────────────────

    def run(self):
        """Main intraday loop. Runs 9:15–15:30 IST."""
        mode = "PAPER" if self.exchange.paper else "LIVE"
        self.log.info("=" * 60)
        self.log.info(f"[{mode}] Intraday bot starting")
        self.log.info(f"Watchlist: {', '.join(self.watchlist)}")
        self.log.info(f"Strategies: ORB={'✓' if self._orb else '✗'} "
                      f"VWAP={'✓' if self._vwap else '✗'} "
                      f"Momentum={'✓' if self._momentum else '✗'}")
        self.log.info("=" * 60)

        # Reset daily state
        if self.exchange.paper:
            try:
                self.exchange.reset_daily_paper()
            except ExchangeError as e:
                alert(self.log, f"Cannot start: {e}", "error")
                return
        equity = self.exchange.get_equity()
        self.risk.start_day(equity)
        self._reset_strategies()

        # Startup reconciliation: catch any broker positions left over from a
        # prior crash/session before we start trading on an empty book.
        self.reconcile_positions("startup")
        self._snapshot_live_state()
        self._write_pidfile()

        self.log.info(f"Capital: ₹{equity:,.2f}")
        self.log.info(f"Risk: max_loss=₹{equity * self.cfg['risk']['max_daily_loss_pct']:,.0f} | "
                      f"max_entries={self.cfg['risk']['max_daily_trades']} | "
                      f"square_off={self.cfg['risk']['square_off_time']}")
        self.log.info("")

        # Wait for market open
        if not self._wait_for_market():
            return

        # Connect websocket (ticks normalized to NSE symbols by exchange)
        self.exchange.ws_connect(self.watchlist, on_tick=self._on_tick)
        self._running = True
        self._last_tick_change = now_ist()
        self._last_new_bar = now_ist()

        try:
            self._main_loop()
        except KeyboardInterrupt:
            self.log.info("Interrupted by user")
        except SessionExpiredError as e:
            alert(self.log, f"⛔ Session expired: {e}", "error")
        except Exception as e:
            alert(self.log, f"⛔ Error: {e}", "error")
            self.log.error("", exc_info=True)
        finally:
            self._shutdown()

    def _main_loop(self):
        """Evaluate strategies only when new completed bars arrive."""
        last_eval = now_ist() - timedelta(minutes=1)
        last_status_log = now_ist()
        last_reconcile = now_ist()
        eval_interval = 30  # seconds
        status_interval = 900  # log status every 15 min
        reconcile_interval = 300  # verify against broker every 5 min

        while self._running:
            now = now_ist()

            # Market closed?
            if now.time() > self._market_close:
                self.log.info("Market closed. Stopping.")
                break

            # Mandatory square-off
            if self.risk.is_square_off_time() and self._positions:
                self._square_off_all("mandatory_3:20pm")
                if self._positions:
                    self.log.error(f"Square-off incomplete: {', '.join(self._positions)}; retrying")
                    time_module.sleep(30)
                    continue
                self._running = False
                break

            # Fast stop/target check every loop (~1s) from cached websocket
            # prices only — never hits REST, so a feed outage can't flood the API.
            if self._positions:
                try:
                    self._check_exits(cached_only=True)
                except Exception as e:
                    self.log.warning(f"⚠ Fast exit check error: {str(e)[:80]}")

            # Evaluate every 30 seconds (full check, REST fallback for prices)
            if (now - last_eval).total_seconds() >= eval_interval:
                try:
                    self._evaluate_all()
                    self._check_exits()
                except SessionExpiredError:
                    raise  # fatal: run() alerts and shuts down, no silent idling
                except Exception as e:
                    self.log.warning(f"⚠ Eval cycle error (retrying next cycle): {str(e)[:80]}")
                self._check_data_health(now)
                self._snapshot_live_state()
                last_eval = now

            # Periodic broker reconciliation (every 5 min)
            if (now - last_reconcile).total_seconds() >= reconcile_interval:
                self.reconcile_positions("periodic")
                last_reconcile = now

            # Periodic status log (every 15 min)
            if (now - last_status_log).total_seconds() >= status_interval:
                self._log_heartbeat()
                last_status_log = now

            # Sleep up to 1s, or wake immediately when a tick crosses a stop.
            self._wake.wait(1)
            self._wake.clear()

    # ─── Strategy Evaluation ──────────────────────────────────────────────────

    def _evaluate_all(self):
        """Evaluate per-symbol strategies on completed bars only."""
        can_trade, reason = self.risk.can_trade()
        if not can_trade:
            return

        if len(self._positions) >= self.cfg["risk"]["max_open_positions"]:
            return

        now = now_ist()
        slot = (now.hour * 60 + now.minute) // 5
        # Breeze publishes a completed bar a few seconds after the boundary;
        # fetching in the first 10s of a slot mostly returns the old count.
        if now.minute % 5 == 0 and now.second < 10:
            return

        for symbol in self.watchlist:
            if symbol in self._positions:
                continue
            if self._bar_slot_seen.get(symbol) == slot:
                continue  # newest bar for this slot already evaluated

            # Fetch bars and filter to completed only
            bars = self._get_completed_bars(symbol)
            if bars is None or len(bars) < 5:
                continue

            # Check if we have a NEW completed bar (avoid re-evaluating same data)
            bar_count = len(bars)
            if bar_count == self._last_bar_counts.get(symbol, 0):
                continue  # no new bar yet, retry next cycle
            self._last_bar_counts[symbol] = bar_count
            self._bar_slot_seen[symbol] = slot
            self._last_new_bar = now_ist()

            today = now_ist().date()
            bars_today = bars[bars.index.date == today]

            signal = None

            # 1. ORB (per-symbol instance)
            if symbol in self._orb:
                orb = self._orb[symbol]
                orb.try_set_range(bars_today)
                if orb._range_set and not bars_today.empty:
                    price = self.exchange.get_ltp(symbol)
                    vol = float(bars_today["volume"].iloc[-1])
                    signal = orb.evaluate(price, vol)

            # 2. VWAP (per-symbol, completed bars only)
            if signal is None and symbol in self._vwap:
                if len(bars_today) >= 14:
                    signal = self._vwap[symbol].evaluate(bars_today)

            # 3. Momentum (per-symbol, completed bars only)
            if signal is None and symbol in self._momentum:
                signal = self._momentum[symbol].evaluate(bars)

            # Execute
            if signal:
                self._execute_entry(signal)
                break  # one entry per cycle

    def _check_exits(self, cached_only: bool = False):
        """
        Check stop/target for open positions using latest price.

        cached_only=True uses websocket prices only (no REST) so it can run every
        second; the 30s cycle runs the full version with REST fallback.
        """
        for symbol, pos in list(self._positions.items()):
            price = self.exchange.get_ltp(symbol, cached_only=cached_only)
            if price <= 0:
                continue

            pos["highest"] = max(pos.get("highest", pos["entry_price"]), price)

            # Stop-loss
            if price <= pos["stop_loss"]:
                self._execute_exit(symbol, price, "stop_loss")
                continue

            # Target
            if pos["target"] > 0 and price >= pos["target"]:
                self._execute_exit(symbol, price, "target_hit")
                continue

            # Trailing (momentum only)
            trail_stop = self._trailing_stop_level(pos)
            if trail_stop is not None and price <= trail_stop:
                self._execute_exit(symbol, price, "trailing_stop")

    def _trailing_stop_level(self, pos: dict) -> float | None:
        """
        Return the active trailing-stop price for a MOMENTUM position, or None
        if the trail has not armed.

        The trail arms only once the high since entry is at least
        `trailing_activation_pct` above entry. Before this gate existed it armed
        on the first tick above entry, which tightened the stop from -0.4% to
        about -0.3% on any trade that briefly went green; 38 of 47 trailing exits
        in 5 weeks of paper trading were losers. Once armed the stop trails
        `trailing_stop_pct` below the high and is never below the hard stop.
        """
        if pos.get("strategy") != "MOMENTUM":
            return None
        mom = self.cfg["momentum"]
        trail_pct = mom.get("trailing_stop_pct", 0.003)
        activation_pct = mom.get("trailing_activation_pct", mom.get("stop_loss_pct", 0.004))
        entry = pos["entry_price"]
        highest = pos.get("highest", entry)
        if highest < entry * (1 + activation_pct):
            return None
        trail_stop = highest * (1 - trail_pct)
        if trail_stop <= pos["stop_loss"]:
            return None
        return trail_stop

    def _check_data_health(self, now: datetime):
        """
        Alert when the market is open but data has gone quiet.

        Two independent signals: no websocket ticks for `stale_ticks_alert_minutes`
        (the feed is down, or every tick is unmapped), and no new completed 5-min
        bar for `stale_bars_alert_minutes` (REST bars failing, or a holiday). Each
        alerts once, then again every 30 minutes while the condition persists.
        """
        if not (time(9, 20) <= now.time() <= time(15, 30)):
            return
        ticks = self.exchange.tick_count
        if ticks != self._last_tick_count:
            self._last_tick_count = ticks
            self._last_tick_change = now
            self._stale_alerted["ticks"] = None

        checks = (
            ("ticks", (now - self._last_tick_change).total_seconds(), self._stale_ticks_secs,
             "no websocket ticks"),
            ("bars", (now - self._last_new_bar).total_seconds(), self._stale_bars_secs,
             "no new completed 5-min bar for any symbol"),
        )
        for key, quiet_secs, limit, what in checks:
            if quiet_secs < limit:
                continue
            last = self._stale_alerted[key]
            if last is not None and (now - last).total_seconds() < 1800:
                continue
            self._stale_alerted[key] = now
            alert(self.log,
                  f"⚠ STALE DATA: {what} for {int(quiet_secs // 60)} min "
                  f"(IST {now.strftime('%H:%M')}). Market holiday, feed outage, or "
                  f"expired session? Positions: {len(self._positions)}.",
                  "error")

    # ─── Reconciliation ───────────────────────────────────────────────────────

    def reconcile_positions(self, context: str = "periodic") -> bool:
        """
        Compare the bot's position book against the broker's actual positions.

        This is the real cure for broker/bot desync: regardless of HOW a drift
        happened (a fill that landed during a cancel, a missed exit, a manual
        trade), this catches it by comparing against the source of truth.

        On any mismatch it HALTS new trading and alerts, so the bot stops acting
        on a wrong picture. It does not auto-trade to "fix" the broker — closing
        or opening on a guess could make things worse; a human reconciles.

        Returns True if the books agree, False if a discrepancy was found.
        """
        try:
            broker = self.exchange.get_broker_positions()
        except Exception as e:
            # Can't verify → don't claim agreement. Warn but don't halt on a
            # transient read error (next cycle retries).
            self.log.warning(f"Reconcile ({context}): could not read broker positions: {e}")
            return True

        bot_qty = {sym: int(p["qty"]) for sym, p in self._positions.items()}
        symbols = set(broker) | set(bot_qty)
        discrepancies = []
        for sym in symbols:
            b = broker.get(sym, 0)
            m = bot_qty.get(sym, 0)
            if b != m:
                if m == 0:
                    discrepancies.append(f"{sym}: broker has {b}, bot has none (orphan)")
                elif b == 0:
                    discrepancies.append(f"{sym}: bot thinks {m}, broker has none (phantom)")
                else:
                    discrepancies.append(f"{sym}: broker {b} vs bot {m} (qty mismatch)")

        if not discrepancies:
            self.log.info(f"✓ Reconcile ({context}): bot and broker agree "
                          f"({len(bot_qty)} position(s))")
            return True

        detail = "; ".join(discrepancies)
        self.risk._halt(f"reconcile_mismatch_{context}")
        alert(self.log,
              f"⛔ POSITION MISMATCH ({context}): {detail}. "
              f"Trading HALTED — reconcile with broker, then `uv run run.py --reset-halt`.",
              "error")
        return False

    # ─── Execution ────────────────────────────────────────────────────────────

    def _execute_entry(self, signal: dict):
        symbol = signal["symbol"]
        price = signal["price"]
        stop_pct = abs(price - signal["stop"]) / price if price > 0 else 0.005
        equity = self.exchange.get_equity()

        sizing = self.risk.sizing_detail(equity, price, stop_pct)
        qty = sizing["qty"]
        if qty <= 0:
            return
        if sizing["bound_by"] == "max_position_pct":
            # Make the cap visible: configured risk says 1%, actual is far lower.
            self.log.info(
                f"Sizing {symbol}: {qty} shares bound by max_position_pct; actual risk "
                f"₹{sizing['risk_amount']:,.0f} ({sizing['risk_pct']:.2%}) vs configured "
                f"{sizing['target_risk_pct']:.2%}")

        result = self.exchange.buy(symbol, qty, signal["stop"], signal["target"])
        if result.get("status") == "FILLED":
            fill_price = result.get("fill_price", price)
            filled_qty = result.get("qty", qty)  # broker-confirmed (may be partial)
            if filled_qty <= 0:
                return

            # Anchor stop/target to the ACTUAL fill price, not the signal price.
            # They can differ (aggressive-limit market fills, slippage); using
            # signal-price levels can place a target below the fill. VWAP's target
            # is an absolute reversion level (target_pct is None) — keep it as-is.
            stop_px = signal["stop"]
            target_px = signal["target"]
            if signal.get("stop_pct"):
                stop_px = round(fill_price * (1 - signal["stop_pct"]), 2)
            if signal.get("target_pct"):
                target_px = round(fill_price * (1 + signal["target_pct"]), 2)

            self._positions[symbol] = {
                "qty": filled_qty, "entry_price": fill_price,
                "stop_loss": stop_px, "target": target_px,
                "strategy": signal["strategy"],
                "entry_time": now_ist().isoformat(),
                "highest": fill_price,
            }
            self.risk.record_entry()  # only entries count

            alert(self.log,
                  f"📥 {signal['strategy']} | BUY {symbol} x{filled_qty} @ ₹{fill_price:.2f} | "
                  f"stop=₹{stop_px:.2f} target=₹{target_px:.2f} | "
                  f"{signal.get('reason', '')}",
                  "warning")
        elif result.get("status") == "DESYNC_RISK":
            # A buy may have filled at the broker without being recorded here.
            # Reconcile now (don't wait for the 5-min cycle) — it will detect any
            # orphan position and halt.
            self.reconcile_positions("post_buy_desync")

    def _execute_exit(self, symbol: str, price: float, reason: str):
        with self._exit_lock:
            pos = self._positions.get(symbol)
            if not pos:
                return

            result = self.exchange.sell(symbol, pos["qty"])
            if result.get("status") == "FILLED":
                fill_price = result.get("fill_price", price)
                exit_qty = result.get("qty", pos["qty"])  # broker-confirmed (may be partial)
                if exit_qty <= 0:
                    alert(self.log, f"EXIT {symbol}: zero qty filled, keeping position", "error")
                    return
                pnl = result.get("pnl", (fill_price - pos["entry_price"]) * exit_qty)
                pnl_pct = (fill_price - pos["entry_price"]) / pos["entry_price"] * 100

                partial = exit_qty < pos["qty"]
                if partial:
                    # Keep the unsold remainder open; only book P&L on what sold.
                    pos["qty"] -= exit_qty
                else:
                    del self._positions[symbol]
                self.risk.record_exit(pnl)  # P&L tracking, no trade counter increment

                self._journal.append({
                    "date": now_ist().strftime("%Y-%m-%d"),
                    "symbol": symbol, "strategy": pos["strategy"],
                    "entry_price": pos["entry_price"], "exit_price": fill_price,
                    "qty": exit_qty, "pnl": round(pnl, 2), "pnl_pct": round(pnl_pct, 2),
                    "fees": round(float(result.get("fees", 0.0)), 2),
                    "reason": reason + ("_partial" if partial else ""),
                    "entry_time": pos["entry_time"],
                    "exit_time": now_ist().isoformat(),
                    "holding_mins": self._holding_minutes(pos["entry_time"]),
                })
                self._save_journal()
                self._store_trade(self._journal[-1])

                icon = "✅" if pnl > 0 else "❌"
                remainder = f" | {pos['qty']} left open" if partial else ""
                alert(self.log,
                      f"📤 {icon} EXIT {symbol} x{exit_qty} @ ₹{fill_price:.2f} | "
                      f"pnl=₹{pnl:+,.2f} ({pnl_pct:+.2f}%) | {reason} | "
                      f"{self._holding_minutes(pos['entry_time'])}min{remainder}",
                      "warning")
            else:
                if result.get("status") == "DESYNC_RISK":
                    # Exit order may still fill at the broker. Keep the position
                    # so we don't double-exit, and flag it for reconciliation.
                    pos["desync"] = True
                    alert(self.log,
                          f"⛔ EXIT DESYNC {symbol}: {result.get('error', '')}. "
                          f"Position retained; reconcile with broker before further action.",
                          "error")
                    # Reconcile now instead of waiting for the 5-min cycle.
                    self.reconcile_positions("post_exit_desync")
                else:
                    alert(self.log, f"EXIT REJECTED {symbol}: {result.get('error', 'No fill')}", "error")

    def _square_off_all(self, reason: str):
        if not self._positions:
            return
        alert(self.log, f"⚡ SQUARE OFF ALL — {reason}", "warning")
        for symbol in list(self._positions.keys()):
            price = self.exchange.get_ltp(symbol) or self._positions[symbol]["entry_price"]
            self._execute_exit(symbol, price, reason)

    # ─── Websocket Callback ───────────────────────────────────────────────────

    def _on_tick(self, symbol: str, price: float, tick: dict):
        """
        Runs on the websocket thread for every mapped tick. It only decides
        whether the main loop should wake up now; the exit itself (which may
        poll the broker for several seconds in live mode) runs on the main
        thread via _check_exits(cached_only=True), so a slow order never
        blocks tick processing and the position book is only mutated from one
        thread.
        """
        pos = self._positions.get(symbol)
        if pos is None:
            return
        trail = self._trailing_stop_level(pos)
        if price <= pos["stop_loss"] or (trail is not None and price <= trail) or \
                (pos.get("target", 0) > 0 and price >= pos["target"]):
            self._wake.set()

    # ─── Helpers ──────────────────────────────────────────────────────────────

    def _get_completed_bars(self, symbol: str) -> pd.DataFrame | None:
        """
        Fetch bars and return only completed ones.

        Failures used to be swallowed silently, so an expired session or a dead
        REST endpoint left the bot heartbeating all day while trading nothing.
        Now a session error aborts the run (the main loop reports it loudly) and
        other errors are logged, rate-limited to one line per 5 minutes.
        """
        try:
            bars = self.exchange.get_intraday_bars(symbol, "5Min", days_back=2)
            if bars.empty:
                return None
            return get_completed_bars(bars, timeframe_minutes=5).between_time("09:15", "15:25")
        except SessionExpiredError:
            raise
        except Exception as e:
            if is_session_error(e):
                raise SessionExpiredError(f"Session expired while fetching bars: {e}") from e
            now = now_ist()
            if (self._bars_error_logged is None or
                    (now - self._bars_error_logged).total_seconds() >= 300):
                self._bars_error_logged = now
                self.log.warning(f"get_intraday_bars({symbol}) failed: {str(e)[:120]}")
            return None

    def _is_trading_day(self, d=None) -> tuple[bool, str]:
        """Weekends and configured NSE holidays are not trading days."""
        d = d or now_ist().date()
        if d.weekday() >= 5:
            return False, f"{d} is a weekend"
        if d.isoformat() in self._holidays:
            return False, f"{d} is an NSE holiday (config market.holidays)"
        return True, ""

    def _wait_for_market(self) -> bool:
        """Wait for market open (IST). Returns False if market closed or not a trading day."""
        ok, why = self._is_trading_day()
        if not ok:
            self.log.info(f"Market is closed: {why}. Not starting.")
            return False
        t = now_ist().time()
        if t >= self._market_close:
            self.log.info(f"Market is closed (past {self._market_close:%H:%M} IST).")
            return False
        if t < self._market_open:
            target = datetime.combine(now_ist().date(), self._market_open)
            target_ist = target.replace(tzinfo=IST)
            wait_secs = (target_ist - now_ist()).total_seconds()
            self.log.info(f"Waiting for market open ({int(wait_secs // 60)} min)...")
            while now_ist().time() < self._market_open:
                time_module.sleep(10)
        return True

    # ─── Pidfile (lets the dashboard know whether the bot is really running) ────

    PID_FILE = "logs/bot.pid"

    def _write_pidfile(self):
        try:
            Path(self.PID_FILE).parent.mkdir(parents=True, exist_ok=True)
            Path(self.PID_FILE).write_text(str(os.getpid()))
        except Exception as e:
            self.log.warning(f"Could not write pidfile: {e}")

    def _remove_pidfile(self):
        try:
            p = Path(self.PID_FILE)
            if p.exists() and p.read_text().strip() == str(os.getpid()):
                p.unlink()
        except Exception:
            pass

    def _reset_strategies(self):
        for s in self._orb.values():
            s.reset_day()
        for s in self._vwap.values():
            s.reset_day()
        for s in self._momentum.values():
            s.reset_day()
        self._positions = {}
        self._last_bar_counts = {}

    def _holding_minutes(self, entry_time_str: str) -> int:
        try:
            entry = datetime.fromisoformat(entry_time_str)
            diff = now_ist() - entry
            return int(diff.total_seconds() / 60)
        except (ValueError, TypeError):
            return 0

    def _shutdown(self):
        if self._positions:
            self._square_off_all("shutdown")
        if self._positions:
            alert(self.log, f"Unclosed positions: {', '.join(self._positions)}. Check broker state.", "error")
        self.exchange.ws_disconnect()
        self._snapshot_live_state()
        self._print_summary()
        self._remove_pidfile()

    def _log_heartbeat(self):
        """Periodic status log so user knows bot is alive."""
        prices = []
        for sym in self.watchlist:
            p = self.exchange.get_ltp(sym)
            if p > 0:
                prices.append(f"{sym}=₹{p:.2f}")
        self.log.info(
            f"♥ Alive | IST={now_ist().strftime('%H:%M')} | "
            f"ticks={self.exchange.tick_count} "
            f"(mapped={self.exchange.mapped_tick_count}, "
            f"ws_prices={len(self.exchange.ws_price_symbols())}/{len(self.watchlist)}) | "
            f"positions={len(self._positions)} | "
            f"entries={self.risk._state.get('entries_today', 0)} | "
            f"{' | '.join(prices[:4])}"
        )

    def _print_summary(self):
        status = self.risk.status()
        self.log.info("")
        self.log.info("── Day Summary ─────────────────────────")
        self.log.info(f"  P&L: ₹{status['current_pnl']:+,.2f} ({status['pnl_pct']:+.2f}%)")
        self.log.info(f"  Entries: {status['entries_today']}")
        self.log.info(f"  Ticks: {self.exchange.tick_count} "
                      f"(mapped to watchlist: {self.exchange.mapped_tick_count})")

        today = now_ist().strftime("%Y-%m-%d")
        today_trades = [t for t in self._journal if t.get("date") == today]
        if today_trades:
            wins = [t for t in today_trades if t["pnl"] > 0]
            self.log.info(f"  Wins: {len(wins)} | Losses: {len(today_trades) - len(wins)}")
            self.log.info(f"  Best: ₹{max(t['pnl'] for t in today_trades):+,.2f}")
            self.log.info(f"  Worst: ₹{min(t['pnl'] for t in today_trades):+,.2f}")

    # ─── Store (dashboard) ──────────────────────────────────────────────────────

    def _store_trade(self, trade: dict):
        """Mirror a completed trade into SQLite. Never breaks trading on failure."""
        store = getattr(self, "_store", None)
        if store is None:
            return
        try:
            store.append_trade(trade)
        except Exception as e:
            self.log.warning(f"Store append_trade failed: {str(e)[:80]}")

    def _snapshot_live_state(self):
        """Write a point-in-time snapshot for the dashboard. Guarded."""
        store = getattr(self, "_store", None)
        if store is None:
            return
        try:
            status = self.risk.status()
            positions = [
                {"symbol": sym, "qty": p["qty"], "entry_price": p["entry_price"],
                 "stop_loss": p.get("stop_loss"), "target": p.get("target"),
                 "strategy": p.get("strategy"),
                 "desync": bool(p.get("desync"))}
                for sym, p in self._positions.items()
            ]
            store.upsert_live_state({
                "date": status["date"],
                "mode": "PAPER" if self.exchange.paper else "LIVE",
                "equity": status["starting_equity"] + status["current_pnl"],
                "starting_equity": status["starting_equity"],
                "realized_pnl": status["current_pnl"],
                "pnl_pct": status["pnl_pct"],
                "entries_today": status["entries_today"],
                "max_daily_trades": self.cfg["risk"]["max_daily_trades"],
                "consecutive_losses": status["consecutive_losses"],
                "halted": status["halted"],
                "halt_reason": status.get("halt_reason"),
                "open_positions": positions,
                "tick_count": self.exchange.tick_count,
                "updated_at": now_ist().isoformat(),
            })
        except Exception as e:
            self.log.warning(f"Store snapshot failed: {str(e)[:80]}")

    # ─── Journal ──────────────────────────────────────────────────────────────

    def _load_journal(self) -> list:
        if Path(self.JOURNAL_FILE).exists():
            with open(self.JOURNAL_FILE) as f:
                journal = json.load(f)
            if not isinstance(journal, list):
                raise ValueError(f"Invalid trade journal: {self.JOURNAL_FILE}")
            return journal
        return []

    def _save_journal(self):
        path = Path(self.JOURNAL_FILE)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        with open(tmp, "w") as f:
            json.dump(self._journal, f, indent=2)
        os.replace(tmp, path)

    def print_journal(self):
        today = now_ist().strftime("%Y-%m-%d")
        today_trades = [t for t in self._journal if t.get("date") == today]
        self.log.info(f"\n── Trade Journal ({today}) ──────────────")
        if not today_trades:
            self.log.info("  No trades today.")
            return
        total_pnl = 0
        for t in today_trades:
            total_pnl += t["pnl"]
            icon = "✅" if t["pnl"] > 0 else "❌"
            fees = f" | fees=₹{t['fees']:.2f}" if t.get("fees") else ""
            self.log.info(
                f"  {icon} {t['symbol']} [{t['strategy']}] | "
                f"₹{t['entry_price']:.2f}→₹{t['exit_price']:.2f} | "
                f"pnl=₹{t['pnl']:+,.2f}{fees} | {t['reason']} | {t['holding_mins']}min"
            )
        self.log.info(f"\n  Total P&L: ₹{total_pnl:+,.2f}")
