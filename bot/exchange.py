"""
Exchange — Breeze API wrapper for intraday trading.

Fixes from review:
  - Paper P&L: get_equity() no longer double-counts realized P&L
  - Symbol mapping: reverse lookup (ICICI code → NSE name) for websocket ticks
  - Position keys always use NSE symbol (not ICICI code)
  - Live fills confirmed via get_order_detail polling (not LTP guess):
    place_order only returns an order_id ack; the real average fill price,
    status and filled quantity are read back from the broker before the
    position is recorded.
"""

import os
import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
from breeze_connect import BreezeConnect

from bot.logger import get_logger, alert

IST = timezone(timedelta(hours=5, minutes=30))


def now_ist() -> datetime:
    return datetime.now(IST)


class SessionExpiredError(Exception):
    pass


class ExchangeError(Exception):
    pass


_SESSION_ERROR_MARKERS = ("session key is expired", "session expired", "authenticate",
                          "check api key", "invalid session", "sessiontoken")


def is_session_error(exc: BaseException) -> bool:
    """True if a Breeze exception means the daily session token is dead."""
    msg = str(exc).lower()
    return any(marker in msg for marker in _SESSION_ERROR_MARKERS)


class IntradayExchange:
    _TF_MAP = {
        "1Min": "1minute", "5Min": "5minute", "15Min": "15minute",
        "30Min": "30minute", "1Hour": "1hour",
    }
    PAPER_STATE = "logs/paper_state.json"
    ORDER_LOG = "logs/orders.json"

    # Live fill confirmation: how long/often to poll get_order_detail after
    # placing an order before giving up. Market orders are routed as aggressive
    # limit orders by the broker, so a fill is not instantaneous.
    FILL_POLL_ATTEMPTS = 10
    FILL_POLL_INTERVAL = 1.0  # seconds between polls
    # Broker status strings (lowercased) that mean the order fully filled.
    _FILLED_STATES = {"executed", "complete", "completed", "filled"}
    # Terminal non-fill states — stop polling immediately.
    _DEAD_STATES = {"rejected", "cancelled", "canceled", "expired"}

    # Paper fill costs. Class-level defaults are zero so unit tests that build an
    # instance without __init__ see cost-free fills; __init__ overrides them from
    # config so real paper runs are charged realistic costs.
    paper_commission_pct = 0.0
    paper_slippage_pct = 0.0

    def __init__(self, paper_cfg: dict | None = None):
        self.paper = os.getenv("BREEZE_PAPER", "true").lower() == "true"
        self.log = get_logger()
        paper_cfg = paper_cfg or {}
        self.paper_commission_pct = float(paper_cfg.get("commission_pct", 0.0005))
        self.paper_slippage_pct = float(paper_cfg.get("slippage_pct", 0.0005))

        try:
            self.api = BreezeConnect(api_key=os.environ["BREEZE_API_KEY"])
            self.api.generate_session(
                api_secret=os.environ["BREEZE_SECRET_KEY"],
                session_token=os.environ["BREEZE_SESSION_TOKEN"],
            )
        except Exception as e:
            if is_session_error(e) or "credentials" in str(e).lower():
                raise SessionExpiredError(
                    f"Session expired: {e}\nRun: uv run run.py --session"
                ) from e
            raise

        # Paper state (persistent)
        self._paper = self._load_paper_state()
        self._orders: list = []

        # Symbol mapping: NSE name ↔ ICICI code (bidirectional)
        self._nse_to_icici: dict[str, str] = {}  # ICICIBANK → ICIBAN
        self._icici_to_nse: dict[str, str] = {}  # ICIBAN → ICICIBANK
        # Websocket ticks do NOT carry stock_code. Equity quote ticks carry
        # `symbol` as an exchange token ("4.1!4963") and `stock_name` as the
        # company name ("ICICI BANK LIMITED"). get_names() returns both, so we
        # record them here at resolve time and translate ticks back to NSE names.
        self._token_to_nse: dict[str, str] = {}  # "4.1!4963" / "4963" → ICICIBANK
        self._name_to_nse: dict[str, str] = {}   # "ICICI BANK LIMITED" → ICICIBANK

        # Websocket
        self._ws_connected = False
        self._ws_prices: dict[str, float] = {}  # keyed by NSE symbol
        self._ws_callbacks: list = []
        self._ws_lock = threading.Lock()
        self._tick_count = 0          # every tick received
        self._mapped_tick_count = 0   # ticks that updated a watchlist price
        self._unmapped_ticks = 0

    # ─── Paper State ──────────────────────────────────────────────────────────

    def _load_paper_state(self) -> dict:
        if Path(self.PAPER_STATE).exists():
            with open(self.PAPER_STATE) as f:
                return json.load(f)
        return {
            "cash": float(os.getenv("BREEZE_PAPER_CAPITAL", "100000")),
            "positions": {},  # NSE symbol → {qty, entry_price}
            "today_date": None,
        }

    def _save_paper_state(self):
        os.makedirs("logs", exist_ok=True)
        tmp = self.PAPER_STATE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self._paper, f, indent=2)
        os.replace(tmp, self.PAPER_STATE)

    def force_close_paper_positions(self) -> list[dict]:
        """
        Close every open paper position so the bot can start again.

        Used by `run.py --close-paper-positions` after a crash or failed
        square-off left paper positions open (which blocks the next start).
        Each position is sold at the current price when one is available,
        otherwise at its entry price (flat) with a note, so the cash is always
        accounted for rather than the position being erased.
        """
        results = []
        for symbol in list(self._paper.get("positions", {}).keys()):
            pos = self._paper["positions"][symbol]
            price = 0.0
            try:
                price = self.get_ltp(symbol)
            except Exception:
                price = 0.0
            note = "ltp"
            if price <= 0:
                price = float(pos["entry_price"])
                note = "no price available; closed flat at entry"
            # Reuse sell() for cost accounting by presenting a fixed price.
            original = self.get_ltp
            self.get_ltp = lambda s, cached_only=False, _p=price: _p
            try:
                result = self.sell(symbol, int(pos["qty"]))
            finally:
                self.get_ltp = original
            results.append({"symbol": symbol, "note": note, **result})
        return results

    def reset_daily_paper(self):
        """Advance the paper trading day without losing open positions."""
        if self._paper.get("positions"):
            raise ExchangeError(
                "Open paper positions must be reconciled before restarting "
                "(run: uv run run.py --close-paper-positions)")
        today = now_ist().strftime("%Y-%m-%d")
        if self._paper.get("today_date") != today:
            self._paper["positions"] = {}
            self._paper["today_date"] = today
            self._save_paper_state()

    # ─── Symbol Resolution (bidirectional) ────────────────────────────────────

    def resolve_symbol(self, nse_symbol: str) -> str:
        """NSE symbol → ICICI internal code."""
        if nse_symbol in self._nse_to_icici:
            return self._nse_to_icici[nse_symbol]
        try:
            resp = self.api.get_names(exchange_code="NSE", stock_code=nse_symbol)
            code = resp.get("isec_stock_code", nse_symbol)
            self._nse_to_icici[nse_symbol] = code
            self._icici_to_nse[code] = nse_symbol
            self._register_tick_keys(nse_symbol, resp)
            if code != nse_symbol:
                self.log.info(f"Resolved {nse_symbol} → {code}")
            return code
        except Exception:
            self._nse_to_icici[nse_symbol] = nse_symbol
            self._icici_to_nse[nse_symbol] = nse_symbol
            return nse_symbol

    def icici_to_nse(self, icici_code: str) -> str:
        """Reverse lookup: ICICI code → NSE symbol."""
        return self._icici_to_nse.get(icici_code, icici_code)

    def _register_tick_keys(self, nse_symbol: str, names_resp: dict) -> None:
        """Record the token and company-name keys a websocket tick will carry."""
        for key in ("isec_token_level1", "isec_token_level2", "isec_token"):
            tok = str(names_resp.get(key) or "").strip()
            if tok:
                self._token_to_nse[tok] = nse_symbol
                # Also index the bare numeric token so "4.1!4963" and "4963" both hit.
                self._token_to_nse[tok.split("!")[-1]] = nse_symbol
        name = str(names_resp.get("company name") or names_resp.get("company_name") or "")
        if name.strip():
            self._name_to_nse[name.strip().upper()] = nse_symbol

    def tick_to_nse(self, tick: dict) -> str | None:
        """
        Translate a Breeze websocket tick to the NSE symbol we trade, or None.

        Lookup order: explicit stock_code (ICICI code), the `symbol` token in
        full ("4.1!4963") or bare ("4963") form, then `stock_name`.
        """
        code = str(tick.get("stock_code") or "").strip()
        if code:
            if code in self._icici_to_nse:
                return self._icici_to_nse[code]
            if code in self._nse_to_icici:
                return code
        token = str(tick.get("symbol") or "").strip()
        if token:
            if token in self._token_to_nse:
                return self._token_to_nse[token]
            bare = token.split("!")[-1]
            if bare in self._token_to_nse:
                return self._token_to_nse[bare]
        name = str(tick.get("stock_name") or "").strip().upper()
        if name and name in self._name_to_nse:
            return self._name_to_nse[name]
        return None

    # ─── Market Data ──────────────────────────────────────────────────────────

    def get_intraday_bars(self, symbol: str, timeframe: str = "5Min",
                          days_back: int = 5) -> pd.DataFrame:
        interval = self._TF_MAP.get(timeframe, "5minute")
        stock_code = self.resolve_symbol(symbol)
        end = now_ist().strftime("%Y-%m-%d")
        start = (now_ist() - timedelta(days=days_back)).strftime("%Y-%m-%d")

        resp = self.api.get_historical_data_v2(
            interval=interval,
            from_date=f"{start}T07:00:00.000Z",
            to_date=f"{end}T17:00:00.000Z",
            stock_code=stock_code,
            exchange_code="NSE",
            product_type="cash",
        )
        rows = resp.get("Success") or []
        if not rows:
            return pd.DataFrame()

        df = pd.DataFrame(rows)
        df[["open", "high", "low", "close", "volume"]] = (
            df[["open", "high", "low", "close", "volume"]].apply(pd.to_numeric, errors="coerce")
        )
        df["datetime"] = pd.to_datetime(df["datetime"])
        return df.set_index("datetime")[["open", "high", "low", "close", "volume"]].sort_index()

    def get_equity(self) -> float:
        """
        Paper equity = cash + market value of open positions.
        No separate today_pnl — cash already reflects realized P&L. Open
        positions are marked at the cached websocket price when one exists,
        otherwise at entry (never a REST call, so this stays cheap).
        """
        if self.paper:
            held_value = 0.0
            for sym, p in self._paper["positions"].items():
                mark = self.get_ltp(sym, cached_only=True) or p["entry_price"]
                held_value += p["qty"] * mark
            return self._paper["cash"] + held_value
        resp = self.api.get_funds()
        try:
            return float(resp["Success"][0]["limit_utilized_amount"] or 0)
        except (KeyError, IndexError, TypeError):
            return 0.0

    def get_ltp(self, symbol: str, cached_only: bool = False) -> float:
        """
        Get last traded price — websocket first, then REST with retry.

        cached_only=True returns the websocket price or 0.0 without touching
        REST. The trader uses it for its fast (1s) stop check so a websocket
        outage never turns into a REST flood.
        """
        with self._ws_lock:
            if symbol in self._ws_prices:
                return self._ws_prices[symbol]
        if cached_only:
            return 0.0
        stock_code = self.resolve_symbol(symbol)
        # Retry up to 3 times on transient API errors
        for attempt in range(3):
            try:
                resp = self.api.get_quotes(
                    stock_code=stock_code, exchange_code="NSE",
                    product_type="cash", expiry_date="", right="", strike_price="",
                )
                return float((resp.get("Success") or [{}])[0].get("ltp", 0))
            except Exception as e:
                if attempt < 2:
                    import time as _t
                    _t.sleep(1)  # wait 1 sec before retry
                    continue
                self.log.warning(f"get_ltp({symbol}) failed after 3 attempts: {e}")
                return 0.0
        return 0.0

    # ─── Orders ───────────────────────────────────────────────────────────────

    def _confirm_fill(self, order_id: str, requested_qty: int) -> dict:
        """
        Poll get_order_detail until the order reaches a terminal state.

        place_order only returns an acknowledgement (order_id); it does NOT
        mean the order filled. Market orders are routed as aggressive limit
        orders, so we must read the executed price back from the broker.

        On timeout the still-working residual is CANCELLED and re-polled before
        returning, so the bot never reports a terminal result while leaving a
        live order that could fill later and desync the broker position.

        Returns a dict:
          {"status": "FILLED",   "fill_price": float, "filled_qty": int}
          {"status": "PARTIAL",  "fill_price": float, "filled_qty": int}
          {"status": "REJECTED", "error": str}
          {"status": "DESYNC_RISK", "error": str, ...}  # cancel failed, order may be live
        """
        last_detail: dict = {}
        for attempt in range(self.FILL_POLL_ATTEMPTS):
            try:
                resp = self.api.get_order_detail(exchange_code="NSE", order_id=order_id)
                rows = resp.get("Success") or []
                if rows:
                    last_detail = rows[0]
                    terminal = self._classify_detail(last_detail, requested_qty)
                    if terminal is not None:
                        return terminal
            except Exception as e:
                self.log.warning(f"get_order_detail({order_id}) attempt {attempt + 1} failed: {e}")

            if attempt < self.FILL_POLL_ATTEMPTS - 1:
                import time as _t
                _t.sleep(self.FILL_POLL_INTERVAL)

        # Timed out without a terminal state → a residual is still working at the
        # broker. Cancel it, then re-poll to learn the true outcome.
        return self._cancel_and_settle(order_id, requested_qty, last_detail)

    def _classify_detail(self, detail: dict, requested_qty: int) -> dict | None:
        """
        Map one get_order_detail row to a terminal result, or None if the order
        is still working (not yet terminal).

        A status that *claims* filled but has no average price yet is treated as
        NOT terminal — the broker can flip status before writing the fill price,
        and accepting it would record a position with entry_price=0.
        """
        status = str(detail.get("status", "")).strip().lower()
        avg_price = float(detail.get("average_price") or 0)
        pending = int(float(detail.get("pending_quantity") or 0))
        cancelled = int(float(detail.get("cancelled_quantity") or 0))
        filled_qty = max(0, requested_qty - pending - cancelled)

        if status in self._DEAD_STATES:
            return {"status": "REJECTED", "error": f"Order {status}"}

        # Fully filled requires a real executed price.
        if filled_qty > 0 and avg_price > 0 and (status in self._FILLED_STATES or pending == 0):
            return {"status": "FILLED", "fill_price": avg_price, "filled_qty": filled_qty}

        # Partial that will not complete (remainder already cancelled by broker).
        if filled_qty > 0 and cancelled > 0 and avg_price > 0:
            return {"status": "PARTIAL", "fill_price": avg_price, "filled_qty": filled_qty}

        return None  # still working, or filled-status without a price yet

    def _cancel_and_settle(self, order_id: str, requested_qty: int,
                           last_detail: dict) -> dict:
        """
        Cancel a timed-out order and re-poll to settle the true fill outcome.

        If the cancel request itself fails, we CANNOT assert the order is dead —
        it may still fill. Return DESYNC_RISK so the caller surfaces a loud alert
        rather than silently claiming REJECTED.
        """
        cancel_ok = False
        try:
            resp = self.api.cancel_order(exchange_code="NSE", order_id=order_id)
            cancel_ok = bool(resp.get("Success"))
        except Exception as e:
            self.log.error(f"cancel_order({order_id}) failed: {e}")

        # Re-poll once after the cancel to capture any fill that landed first.
        detail = last_detail
        try:
            import time as _t
            _t.sleep(self.FILL_POLL_INTERVAL)
            resp = self.api.get_order_detail(exchange_code="NSE", order_id=order_id)
            rows = resp.get("Success") or []
            if rows:
                detail = rows[0]
        except Exception as e:
            self.log.warning(f"post-cancel get_order_detail({order_id}) failed: {e}")

        status = str(detail.get("status", "")).strip().lower()
        avg_price = float(detail.get("average_price") or 0)
        pending = int(float(detail.get("pending_quantity") or requested_qty))
        cancelled = int(float(detail.get("cancelled_quantity") or 0))
        filled_qty = max(0, requested_qty - pending - cancelled)

        if not cancel_ok and pending > 0 and status not in self._DEAD_STATES:
            # Cancel didn't confirm and quantity is still working — treat as a
            # live-order hazard. Caller must reconcile with the broker.
            return {"status": "DESYNC_RISK", "order_id": order_id,
                    "fill_price": avg_price, "filled_qty": filled_qty,
                    "error": (f"Timed out and cancel unconfirmed for {order_id}; "
                              f"{pending} qty may still be working — reconcile with broker")}

        if filled_qty > 0 and avg_price > 0:
            return {"status": "PARTIAL", "fill_price": avg_price, "filled_qty": filled_qty}
        return {"status": "REJECTED",
                "error": f"Order cancelled after timeout, no fill: {order_id}"}

    def buy(self, symbol: str, qty: int, stop_loss: float = 0,
            target: float = 0) -> dict:
        """Buy order. Position keyed by NSE symbol."""
        if qty <= 0:
            return {"status": "REJECTED", "error": "Quantity must be positive"}
        price = self.get_ltp(symbol)
        if price <= 0:
            return {"status": "REJECTED", "error": "No price"}

        if self.paper:
            if symbol in self._paper["positions"]:
                return {"status": "REJECTED", "error": "Position already open"}
            # Adverse slippage on the fill, plus commission on the notional.
            fill = round(price * (1 + self.paper_slippage_pct), 2)
            fee = round(fill * qty * self.paper_commission_pct, 2)
            cost = fill * qty + fee
            if cost > self._paper["cash"]:
                return {"status": "REJECTED", "error": "Insufficient funds"}
            # Deduct cost from cash (cash goes down, position value goes up)
            self._paper["cash"] -= cost
            self._paper["positions"][symbol] = {
                "qty": qty, "entry_price": fill,
                "stop_loss": stop_loss, "target": target,
                "entry_fee": fee,  # total entry commission for this lot
            }
            self._save_paper_state()
            self._log_order(symbol, "buy", qty, fill, "FILLED")
            return {"status": "FILLED", "fill_price": fill, "qty": qty, "fees": fee}

        # Live order. SEBI rules route "market" as an aggressive limit order,
        # and place_order only returns an acknowledgement — not a fill. We must
        # read the executed average price back via get_order_detail.
        stock_code = self.resolve_symbol(symbol)
        resp = self.api.place_order(
            stock_code=stock_code, exchange_code="NSE",
            product="margin", action="buy", order_type="market",
            stoploss="", quantity=str(qty), price="0", validity="day",
        )
        ack = resp.get("Success") or {}
        order_id = ack.get("order_id", "") if isinstance(ack, dict) else ""
        if not order_id:
            self._log_order(symbol, "buy", qty, price, "REJECTED")
            return {"status": "REJECTED", "error": resp.get("Error") or "No order_id in response"}

        fill = self._confirm_fill(order_id, qty)
        if fill["status"] in ("FILLED", "PARTIAL"):
            filled_qty = fill["filled_qty"]
            fill_price = fill["fill_price"]
            self._log_order(symbol, "buy", filled_qty, fill_price, fill["status"])
            if fill["status"] == "PARTIAL":
                self.log.warning(
                    f"Partial BUY fill {symbol}: {filled_qty}/{qty} @ ₹{fill_price:.2f}"
                )
            return {"status": "FILLED", "fill_price": fill_price,
                    "order_id": order_id, "qty": filled_qty}

        self._log_order(symbol, "buy", qty, price, fill["status"])
        if fill["status"] == "DESYNC_RISK":
            alert(self.log,
                  f"⛔ DESYNC RISK on BUY {symbol}: {fill.get('error')}. "
                  f"A buy order may still fill — reconcile broker before trading {symbol}.",
                  "error")
            return {"status": "DESYNC_RISK",
                    "error": fill.get("error"), "order_id": order_id}
        return {"status": "REJECTED",
                "error": fill.get("error") or f"Order not filled ({fill['status']}): {order_id}",
                "order_id": order_id}

    def sell(self, symbol: str, qty: int) -> dict:
        """Sell/exit order. Returns P&L."""
        if qty <= 0:
            return {"status": "REJECTED", "error": "Quantity must be positive"}
        price = self.get_ltp(symbol)
        if price <= 0:
            return {"status": "REJECTED", "error": "No price"}

        if self.paper:
            pos = self._paper["positions"].get(symbol)
            if not pos or pos["qty"] <= 0:
                return {"status": "REJECTED", "error": "No position"}
            actual_qty = min(qty, pos["qty"])
            fill = round(price * (1 - self.paper_slippage_pct), 2)
            exit_fee = round(fill * actual_qty * self.paper_commission_pct, 2)
            # Attribute the entry commission proportionally to the lot being sold.
            entry_fee_total = float(pos.get("entry_fee", 0.0))
            entry_fee = round(entry_fee_total * actual_qty / pos["qty"], 2)
            fees = round(entry_fee + exit_fee, 2)
            pnl = (fill - pos["entry_price"]) * actual_qty - fees
            # Add sale proceeds back to cash, net of exit commission
            self._paper["cash"] += fill * actual_qty - exit_fee
            if actual_qty == pos["qty"]:
                del self._paper["positions"][symbol]
            else:
                pos["qty"] -= actual_qty
                pos["entry_fee"] = round(entry_fee_total - entry_fee, 2)
            self._save_paper_state()
            self._log_order(symbol, "sell", actual_qty, fill, "FILLED")
            return {"status": "FILLED", "fill_price": fill, "qty": actual_qty,
                    "pnl": round(pnl, 2), "fees": fees}

        # Live exit. Same as buy: confirm the real executed price via polling.
        stock_code = self.resolve_symbol(symbol)
        resp = self.api.place_order(
            stock_code=stock_code, exchange_code="NSE",
            product="margin", action="sell", order_type="market",
            stoploss="", quantity=str(qty), price="0", validity="day",
        )
        ack = resp.get("Success") or {}
        order_id = ack.get("order_id", "") if isinstance(ack, dict) else ""
        if not order_id:
            self._log_order(symbol, "sell", qty, price, "REJECTED")
            return {"status": "REJECTED", "error": resp.get("Error") or "No order_id in response"}

        fill = self._confirm_fill(order_id, qty)
        if fill["status"] in ("FILLED", "PARTIAL"):
            filled_qty = fill["filled_qty"]
            fill_price = fill["fill_price"]
            self._log_order(symbol, "sell", filled_qty, fill_price, fill["status"])
            if fill["status"] == "PARTIAL":
                self.log.warning(
                    f"Partial SELL fill {symbol}: {filled_qty}/{qty} @ ₹{fill_price:.2f} "
                    f"— {qty - filled_qty} shares still open, reconcile with broker"
                )
            return {"status": "FILLED", "fill_price": fill_price,
                    "order_id": order_id, "qty": filled_qty}

        self._log_order(symbol, "sell", qty, price, fill["status"])
        if fill["status"] == "DESYNC_RISK":
            alert(self.log,
                  f"⛔ DESYNC RISK on SELL {symbol}: {fill.get('error')}. "
                  f"Exit order may still fill — do NOT re-exit blindly; reconcile with broker.",
                  "error")
            return {"status": "DESYNC_RISK",
                    "error": fill.get("error"), "order_id": order_id}
        return {"status": "REJECTED",
                "error": fill.get("error") or f"Order not filled ({fill['status']}): {order_id}",
                "order_id": order_id}

    def get_broker_positions(self) -> dict[str, int]:
        """
        Return the source-of-truth open long quantities keyed by NSE symbol.

        Paper mode is self-consistent (its own book is the truth). Live mode
        reads get_portfolio_positions and normalizes ICICI codes to NSE symbols.
        Used by the trader's reconciliation to detect broker/bot drift.
        """
        if self.paper:
            return {sym: int(p["qty"]) for sym, p in self._paper["positions"].items()
                    if int(p.get("qty", 0)) > 0}

        positions: dict[str, int] = {}
        resp = self.api.get_portfolio_positions()
        for pos in (resp.get("Success") or []):
            qty = int(float(pos.get("quantity", 0) or 0))
            if qty <= 0:
                continue
            # Intraday long positions only (margin/MIS). Sells net against buys
            # per symbol so a flat round-trip nets to zero.
            nse_sym = self.icici_to_nse(pos.get("stock_code", ""))
            action = str(pos.get("action", "")).strip().lower()
            signed = qty if action in ("", "buy") else -qty
            positions[nse_sym] = positions.get(nse_sym, 0) + signed
        return {sym: q for sym, q in positions.items() if q > 0}

    def square_off_all(self) -> list:
        """Force-close ALL positions."""
        results = []
        if self.paper:
            for symbol in list(self._paper["positions"].keys()):
                pos = self._paper["positions"][symbol]
                result = self.sell(symbol, pos["qty"])
                results.append({"symbol": symbol, **result})
            return results
        resp = self.api.get_portfolio_positions()
        for pos in (resp.get("Success") or []):
            if float(pos.get("quantity", 0)) > 0:
                nse_sym = self.icici_to_nse(pos["stock_code"])
                result = self.sell(nse_sym, int(pos["quantity"]))
                results.append({"symbol": nse_sym, **result})
        return results

    # ─── Order Log ────────────────────────────────────────────────────────────

    def _log_order(self, symbol: str, side: str, qty: int, price: float, status: str):
        self._orders.append({
            "time": now_ist().strftime("%H:%M:%S"),
            "symbol": symbol, "side": side, "qty": qty,
            "price": price, "status": status,
            "mode": "paper" if self.paper else "live",
        })

    def get_today_orders(self) -> list:
        return self._orders

    # ─── Websocket (symbol-normalized) ────────────────────────────────────────

    def ws_connect(self, symbols: list[str], on_tick=None):
        """Connect websocket. Prices are stored keyed by NSE symbol."""
        if self._ws_connected:
            return
        if on_tick:
            self._ws_callbacks.append(on_tick)

        def _handle_tick(ticks):
            try:
                tick = json.loads(ticks) if isinstance(ticks, str) else ticks
                if not isinstance(tick, dict):
                    return
                self._tick_count += 1
                # Ticks carry a token ("4.1!4963") and company name, not the
                # NSE symbol — translate via the keys recorded in resolve_symbol.
                nse_symbol = self.tick_to_nse(tick)
                ltp = tick.get("last") or tick.get("ltp")
                if nse_symbol is None:
                    self._unmapped_ticks += 1
                    if self._unmapped_ticks in (1, 100, 1000):
                        self.log.warning(
                            f"Websocket tick not mapped to a watchlist symbol "
                            f"(count={self._unmapped_ticks}): "
                            f"symbol={tick.get('symbol')!r} stock_name={tick.get('stock_name')!r}")
                    return
                if ltp:
                    price = float(ltp)
                    with self._ws_lock:
                        self._ws_prices[nse_symbol] = price
                        self._mapped_tick_count += 1
                    for cb in self._ws_callbacks:
                        try:
                            cb(nse_symbol, price, tick)
                        except Exception as e:
                            self.log.error(f"Tick callback error: {e}")
            except Exception as e:
                self.log.error(f"Tick parse error: {e}")

        self.api.on_ticks = _handle_tick
        try:
            self.api.ws_connect()
            for symbol in symbols:
                stock_code = self.resolve_symbol(symbol)
                self.api.subscribe_feeds(
                    exchange_code="NSE", stock_code=stock_code,
                    product_type="cash", get_exchange_quotes=True,
                    get_market_depth=False,
                )
            self._ws_connected = True
            self.log.info(f"Websocket connected: {', '.join(symbols)}")
        except Exception as e:
            self.log.error(f"WS connect failed: {e}")

    def ws_disconnect(self):
        if self._ws_connected:
            try:
                self.api.ws_disconnect()
            except Exception:
                pass
            self._ws_connected = False

    @property
    def tick_count(self) -> int:
        return self._tick_count

    @property
    def mapped_tick_count(self) -> int:
        """Ticks that actually updated a watchlist price (the number that matters)."""
        return self._mapped_tick_count

    def ws_price_symbols(self) -> set[str]:
        with self._ws_lock:
            return set(self._ws_prices)
