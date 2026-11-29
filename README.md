# Intraday Trading Bot — ICICI Direct (Breeze API)

A real-time day trading bot that runs during NSE market hours (9:15 AM — 3:30 PM IST), executes intraday strategies via websocket feeds, and attempts to close positions from 3:20 PM.

---

## Key Differences from Swing Trading

| | Swing Trading | Day Trading (this bot) |
|--|---|---|
| Hold time | Days to weeks | Minutes to hours |
| Close by EOD? | No | **Yes, mandatory 3:20 PM** |
| Timeframe | Daily candles | 5-minute candles |
| Data source | REST API (polled) | Websocket (real-time) |
| Trades per day | 0 (most days) | 2-8 |
| Screen time | 5 min at 4 PM | Active during market hours |
| Capital at risk overnight | Yes | Possible if exits fail |

---

## Strategies

### 1. Opening Range Breakout (ORB)
- Defines the high/low of first 15 minutes (9:15–9:30)
- Buys on breakout above range with volume confirmation
- Default stop 0.5% below entry, target 1.0% above entry
- Active: 9:30–10:30 only

### 2. VWAP Mean Reversion
- Disabled by default; when enabled, uses the configured VWAP deviation and RSI thresholds
- Targets reversion back to VWAP
- Active: 10:00–15:00

### 3. Momentum Scalping
- EMA 5/13 crossover on 5-min chart with configured RSI and volume thresholds
- Trailing stop (0.3% below the high) that arms only once the trade is up `trailing_activation_pct` (default 0.4%); before that the hard stop applies
- Active: 9:45–15:00

---

## Risk Rules (HARD LIMITS)

| Rule | Limit | Action |
|------|-------|--------|
| Daily loss | 2% or ₹2,000 | HALT all trading |
| Daily trades | 8 max | Stop entering |
| Consecutive losses | 3 in a row | HALT |
| Positions | 2 max simultaneous | Queue signals |
| No new trades | After 3:00 PM | Wait for tomorrow |
| **Square-off** | **3:20 PM** | **Force close ALL** |

---

## Daily Workflow

### Morning (Before 9:15 AM IST)

```bash
# 1. Refresh session token (daily!)
uv run run.py --session
# → open URL, login, paste token in .env

# 2. Start the bot
uv run run.py
```

### During Market Hours (9:15–15:30)

The bot runs automatically:
- Connects to websocket for real-time prices
- Evaluates strategies every 30 seconds
- Enters/exits positions based on signals
- Logs every action to console and file

### After Market Close

```bash
# Review today's performance
uv run run.py --journal
uv run run.py --status
```

---

## Commands

| Command | Description |
|---------|-------------|
| `uv run run.py` | Start intraday bot (runs until 3:30 PM) |
| `uv run run.py --status` | Show saved session P&L and risk |
| `uv run run.py --journal` | Show today's trade log |
| `uv run run.py --session` | Print login URL for token |
| `uv run run.py --set-token <value>` | Save today's session token into `.env` (add `--start` to also launch) |
| `uv run run.py --reset-halt` | Clear risk halt (a position-mismatch halt persists across days until cleared) |
| `uv run run.py --close-paper-positions` | Flatten paper positions left open by a crash so the bot can start again |
| `uv run run.py --import-journal` | Backfill `trade_journal.json` into the dashboard DB (idempotent) |
| `uv run backtest.py` | Replay saved sessions through the live strategy classes within the configured dates |
| `uv run web.py` | Start the localhost-only live dashboard (http://127.0.0.1:5000) |

---

## Setup

```bash
cd day-trading
uv sync

# Copy credentials from your swing trading .env
cp ../trading/.env .env

# Start paper trading
uv run run.py
```

---

## Live Dashboard

A web dashboard shows live status (equity, P&L, entries used, halt
state, open positions) and trades, refreshing every 3 seconds. A date selector
in the Trades section switches between **Today** (follows the live day), **All
history**, or any specific past trading day, with a per-day P&L / win-loss
summary.

```bash
# Terminal 1 — the bot (writes logs/trading.db)
uv run run.py

# Terminal 2 — the dashboard (reads logs/trading.db)
uv run web.py            # → http://127.0.0.1:5000
uv run web.py --port 8080
```

How it works:
- The bot writes trades and a live-state snapshot to a SQLite database
  (`logs/trading.db`) in WAL mode, **alongside** the existing JSON journal — the
  JSON files are unchanged, so nothing breaks if the DB is unavailable.
- `web.py` is a separate process. The dashboard itself **only reads** the
  database and never places or cancels orders. Endpoints: `/` (dashboard),
  `/api/status`, `/api/dates`, `/api/trades?date=today|all|YYYY-MM-DD`.
- The `/token` page has two write actions, both refused unless `DASHBOARD_TOKEN`
  is set: saving a fresh Breeze session token to `.env` (verified against the
  broker first) and starting the bot, which only works when `BREEZE_PAPER=true`.
- "Bot running" on the dashboard is read from `logs/bot.pid`, which the bot
  writes at startup and removes at shutdown.

⚠️ **Security:** by default the dashboard binds to `127.0.0.1` only and has **no
authentication** — safe for local use or an SSH tunnel. To reach it by IP over a
**trusted private VPN**, run `uv run web.py --host 0.0.0.0` and set
`DASHBOARD_TOKEN=<long-random-secret>` in `.env`: the first visit with
`?token=<secret>` sets an auth cookie, and any request without it returns 401.
This is a single shared secret over HTTP — a backstop to the VPN, not real auth.
**Never port-forward it to the public internet** without proper auth + TLS. See
`deploy/README-pi.md` for the full VPN + token setup.

---

## File Structure

```
day-trading/
├── run.py              # Entry point
├── web.py              # Live dashboard (read-only, plus gated /token page)
├── config.yaml         # All strategy + risk params
├── .env                # API credentials
├── bot/
│   ├── exchange.py     # Breeze API + websocket + MIS orders
│   ├── strategy.py     # ORB + VWAP + Momentum strategies
│   ├── risk.py         # Intraday risk limits + square-off
│   ├── trader.py       # Core execution engine
│   ├── store.py        # SQLite store (WAL) for the dashboard
│   └── logger.py       # Logging + alerts
└── logs/
    ├── YYYYMMDD.log    # Daily log
    ├── trades.log      # Trade alerts
    ├── trade_journal.json  # Full history (JSON)
    ├── trading.db          # SQLite store (trades + live state) for dashboard
    ├── risk_state.json     # Daily risk counters
    └── paper_state.json    # Paper trading state
```

---

## Safety

- The bot retries square-off after 3:20 PM and alerts if positions remain; verify actual fills with the broker
- **Paper mode by default** — set `BREEZE_PAPER=true` in `.env`
- Paper fills are charged slippage and commission from the `paper:` section of `config.yaml` (buys fill above the last price, sells below, both pay commission); each journal row records `fees`. Set these to match your ICICI Direct plan so paper P&L is comparable to live
- The bot refuses to start on weekends and on dates listed under `market.holidays` in `config.yaml`; keep that list current each year
- During market hours the bot alerts (log + Slack) if the websocket delivers no ticks for `stale_ticks_alert_minutes` or no new 5-min bar arrives for `stale_bars_alert_minutes`
- Websocket ticks are mapped to watchlist symbols via the token and company name returned by `get_names`; the heartbeat shows `mapped=` and `ws_prices=` so you can see the feed is actually being used. Stops are checked every second from cached websocket prices and every 30 s with a REST fallback
- Open paper positions block restart until reconciled; use `--close-paper-positions`, which sells them (at the current price, or flat at entry if no price is available) so the cash is accounted for
- Position sizing: with 0.4 to 0.5% stops the 15% allocation cap binds before the 1% risk rule, so actual risk per trade is about 0.06% of equity. The bot logs the effective risk on every entry. Decide deliberately before changing `max_position_pct` or `risk_per_trade_pct`
- Log timestamps and daily log file names are in IST regardless of the host timezone
- An expired session mid-day now stops the bot with an alert instead of leaving it idle
- Daily loss limits use realized P&L only; `max_drawdown_pct` is not enforced
- Websocket stops only work while the bot is connected; live orders are confirmed against the broker's executed price (polled via `get_order_detail`), partial fills are reported and reconciled, and a timed-out order is cancelled before returning — if the cancel is not confirmed the bot flags `DESYNC_RISK` and keeps/retains the position for manual reconciliation rather than assuming an outcome
- If the bot crashes with live positions, reconcile them with the broker before restarting
- Position reconciliation: at startup, every 5 min, and immediately after any `DESYNC_RISK` order result, the bot compares its own book against the broker's actual positions (`get_portfolio_positions`). Any mismatch — an orphan broker position, a phantom bot position, or a quantity difference — HALTS new trading and alerts; clear it with `uv run run.py --reset-halt` after reconciling. The bot never auto-trades to "fix" a mismatch, since guessing could make it worse

---

## ⚠️ Disclaimer

This is for **educational purposes only**. Day trading carries extreme risk. Most retail day traders lose money. Never trade with money you cannot afford to lose.
