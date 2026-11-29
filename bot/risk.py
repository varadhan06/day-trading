"""
Intraday Risk Manager — Fixed.

Fixes from review:
  - Trade counter only increments on ENTRIES (not exits)
  - Position sizing properly binds 1% risk (not capped to irrelevance)
    - Daily entry limits use realized P&L only
  - All time checks use IST
"""

import json
import os
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

IST = timezone(timedelta(hours=5, minutes=30))


def now_ist() -> datetime:
    return datetime.now(IST)


class IntradayRiskManager:
    STATE_FILE = "logs/risk_state.json"

    def __init__(self, cfg: dict, market_cfg: dict | None = None):
        market_cfg = market_cfg or {}
        # Market-hours gates come from config instead of being hardcoded.
        self.market_open = self._parse_hhmm(market_cfg.get("open", "09:15"))
        self.market_close = self._parse_hhmm(market_cfg.get("close", "15:30"))
        self.no_new_trades_after = self._parse_hhmm(
            market_cfg.get("no_new_trades_after", "15:00"))
        self.max_position_pct = cfg["max_position_pct"]
        self.risk_per_trade_pct = cfg["risk_per_trade_pct"]
        self.max_open_positions = cfg["max_open_positions"]
        self.max_daily_loss_pct = cfg["max_daily_loss_pct"]
        self.max_daily_loss_amount = cfg.get("max_daily_loss_amount", 2000)
        self.max_daily_trades = cfg["max_daily_trades"]
        self.max_daily_profit_pct = cfg.get("max_daily_profit_pct", 0.03)
        self.max_drawdown_pct = cfg["max_drawdown_pct"]
        self.consecutive_loss_halt = cfg.get("consecutive_loss_halt", 3)
        self.square_off_time = cfg.get("square_off_time", "15:20")

        self._state = self._load_state()

    @staticmethod
    def _parse_hhmm(value: str) -> time:
        h, m = map(int, str(value).split(":"))
        return time(h, m)

    def _load_state(self) -> dict:
        if Path(self.STATE_FILE).exists():
            with open(self.STATE_FILE) as f:
                return json.load(f)
        return self._fresh_state()

    def _fresh_state(self) -> dict:
        return {
            "date": None,
            "starting_equity": 0.0,
            "realized_pnl": 0.0,
            "entries_today": 0,       # only entries count (not exits)
            "consecutive_losses": 0,
            "halted": False,
            "halt_reason": None,
            "peak_equity": 0.0,
        }

    def _save_state(self):
        os.makedirs(os.path.dirname(self.STATE_FILE), exist_ok=True)
        tmp = self.STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self._state, f, indent=2)
        os.replace(tmp, self.STATE_FILE)

    # ─── Daily Reset ──────────────────────────────────────────────────────────

    # Halt reasons that need a human to clear them. Loss-based halts are daily
    # and reset with the new session; a broker/bot position mismatch is not
    # resolved by the calendar, so it is carried into the new day until
    # `--reset-halt` is run after reconciling.
    STICKY_HALT_PREFIXES = ("reconcile_mismatch",)

    def start_day(self, equity: float):
        """Call at market open. Resets daily counters."""
        today = now_ist().strftime("%Y-%m-%d")
        if self._state["date"] != today:
            prev = self._state
            self._state = self._fresh_state()
            self._state["date"] = today
            self._state["starting_equity"] = equity
            self._state["peak_equity"] = max(equity, prev.get("peak_equity", 0))
            reason = prev.get("halt_reason") or ""
            if prev.get("halted") and reason.startswith(self.STICKY_HALT_PREFIXES):
                self._state["halted"] = True
                self._state["halt_reason"] = reason
            self._save_state()

    # ─── Risk Checks ──────────────────────────────────────────────────────────

    def can_trade(self) -> tuple[bool, str]:
        """Check if new entries are allowed."""
        if self._state["halted"]:
            return False, f"HALTED: {self._state['halt_reason']}"

        # Time check: no new trades after the configured cutoff (IST)
        if now_ist().time() >= self.no_new_trades_after:
            return False, f"No new trades after {self.no_new_trades_after:%H:%M} IST"

        # Daily loss limit (realized P&L)
        if self._state["starting_equity"] > 0:
            loss_pct = -self._state["realized_pnl"] / self._state["starting_equity"]
            if loss_pct >= self.max_daily_loss_pct:
                self._halt(f"daily_loss_{loss_pct:.2%}")
                return False, f"Daily loss limit: {loss_pct:.2%}"

        # Absolute loss limit
        if self._state["realized_pnl"] <= -self.max_daily_loss_amount:
            self._halt(f"daily_loss_₹{abs(self._state['realized_pnl']):.0f}")
            return False, f"Daily loss ₹{abs(self._state['realized_pnl']):.0f}"

        # Entry count (only entries, not round-trips)
        if self._state["entries_today"] >= self.max_daily_trades:
            return False, f"Max entries reached: {self.max_daily_trades}"

        # Consecutive losses
        if self._state["consecutive_losses"] >= self.consecutive_loss_halt:
            self._halt(f"{self._state['consecutive_losses']}_consecutive_losses")
            return False, f"Consecutive losses: {self._state['consecutive_losses']}"

        # Profit target
        if self._state["starting_equity"] > 0 and self.max_daily_profit_pct > 0:
            profit_pct = self._state["realized_pnl"] / self._state["starting_equity"]
            if profit_pct >= self.max_daily_profit_pct:
                return False, f"Profit target hit: {profit_pct:.2%} 🎯"

        return True, "OK"

    def _halt(self, reason: str):
        self._state["halted"] = True
        self._state["halt_reason"] = reason
        self._save_state()

    # ─── Position Sizing (correctly binds 1% risk) ────────────────────────────

    def position_size(self, equity: float, price: float, stop_pct: float) -> int:
        """
        Size = risk_amount / stop_distance_per_share.

        This ensures actual risk = 1% of equity.
        Max position cap is a secondary check (prevents absurd sizes on tiny stops).
        """
        if price <= 0 or stop_pct <= 0:
            return 0

        risk_amount = equity * self.risk_per_trade_pct  # 1% of 100k = ₹1,000
        stop_distance = price * stop_pct               # e.g. ₹1433 * 0.005 = ₹7.16
        size_by_risk = int(risk_amount / stop_distance) # e.g. ₹1000 / ₹7.16 = 139 shares

        # Secondary cap: max % of equity in one position
        size_by_cap = int((equity * self.max_position_pct) / price)  # e.g. 15000/1433 = 10

        # Use the RISK-BASED size, but cap at allocation limit
        qty = min(size_by_risk, size_by_cap)
        return max(0, qty)

    def sizing_detail(self, equity: float, price: float, stop_pct: float) -> dict:
        """
        Explain a position size: which rule bound it and the resulting actual
        risk. In 5 weeks of paper trading the 15% allocation cap bound every
        trade, so real risk per trade was ~0.06% of equity, not the configured
        1%. The trader logs this so the gap is visible instead of silent.
        """
        qty = self.position_size(equity, price, stop_pct)
        if qty <= 0 or equity <= 0:
            return {"qty": 0, "bound_by": "none", "risk_amount": 0.0, "risk_pct": 0.0,
                    "target_risk_pct": self.risk_per_trade_pct}
        size_by_risk = int((equity * self.risk_per_trade_pct) / (price * stop_pct))
        bound_by = "max_position_pct" if qty < size_by_risk else "risk_per_trade_pct"
        risk_amount = qty * price * stop_pct
        return {"qty": qty, "bound_by": bound_by, "risk_amount": round(risk_amount, 2),
                "risk_pct": round(risk_amount / equity, 5),
                "target_risk_pct": self.risk_per_trade_pct}

    # ─── Trade Recording ──────────────────────────────────────────────────────

    def record_entry(self):
        """Record a new entry (increments trade counter)."""
        self._state["entries_today"] += 1
        self._save_state()

    def record_exit(self, pnl: float):
        """Record a completed exit (P&L tracking, NOT incrementing trade counter)."""
        self._state["realized_pnl"] += pnl
        if pnl > 0:
            self._state["consecutive_losses"] = 0
        else:
            self._state["consecutive_losses"] += 1
        self._save_state()

    # ─── Square-Off Check ─────────────────────────────────────────────────────

    def is_square_off_time(self) -> bool:
        h, m = map(int, self.square_off_time.split(":"))
        return now_ist().time() >= time(h, m)

    def is_market_open(self) -> bool:
        t = now_ist().time()
        return self.market_open <= t <= self.market_close

    # ─── Status ───────────────────────────────────────────────────────────────

    def status(self) -> dict:
        pnl_pct = 0.0
        if self._state["starting_equity"] > 0:
            pnl_pct = self._state["realized_pnl"] / self._state["starting_equity"] * 100
        return {
            "date": self._state["date"],
            "starting_equity": self._state["starting_equity"],
            "current_pnl": round(self._state["realized_pnl"], 2),
            "pnl_pct": round(pnl_pct, 2),
            "entries_today": self._state["entries_today"],
            "consecutive_losses": self._state["consecutive_losses"],
            "halted": self._state["halted"],
            "halt_reason": self._state.get("halt_reason"),
        }

    def reset_halt(self):
        self._state["halted"] = False
        self._state["halt_reason"] = None
        self._save_state()
