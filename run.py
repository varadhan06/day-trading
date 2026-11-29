"""
Intraday Trading Bot — Entry Point

Usage:
  uv run run.py              # start intraday bot (runs 9:15 AM → 3:30 PM IST)
  uv run run.py --status     # show today's P&L and risk status
  uv run run.py --journal    # show today's trade history
  uv run run.py --session    # print Breeze login URL for token refresh
  uv run run.py --set-token <value>          # save today's token into .env
  uv run run.py --set-token <value> --start  # save token AND start the bot
  uv run run.py --reset-halt # clear risk halt after review
  uv run run.py --close-paper-positions  # flatten paper book left open by a crash
"""

import argparse
import yaml
from dotenv import load_dotenv

load_dotenv()

with open("config.yaml") as f:
    cfg = yaml.safe_load(f)


def print_session_url():
    import os
    api_key = os.environ["BREEZE_API_KEY"]
    login_url = f"https://api.icicidirect.com/apiuser/login?api_key={api_key}"
    print("\n── Session Token Setup ──────────────────────")
    print(f"1. Open: {login_url}")
    print("2. Log in with ICICI Direct credentials")
    print("3. Copy 'apisession' value from redirect URL")
    print("4. Set BREEZE_SESSION_TOKEN=<value> in .env\n")


def set_token(token: str):
    """
    Write/replace BREEZE_SESSION_TOKEN in .env with the freshly obtained value.

    This does NOT eliminate the daily manual step — you still have to log in to
    ICICI in a browser to get the token (Breeze gives no programmatic way to mint
    one). It just makes applying it a single command instead of hand-editing .env,
    which matters on a headless Raspberry Pi.
    """
    from pathlib import Path
    token = token.strip()
    if not token:
        print("❌ Empty token; nothing written.")
        return False
    env_path = Path(".env")
    lines = env_path.read_text().splitlines() if env_path.exists() else []
    key = "BREEZE_SESSION_TOKEN"
    replaced = False
    for i, line in enumerate(lines):
        # Match the key at line start, ignoring surrounding whitespace.
        if line.strip().startswith(f"{key}="):
            lines[i] = f"{key}={token}"
            replaced = True
            break
    if not replaced:
        lines.append(f"{key}={token}")
    env_path.write_text("\n".join(lines) + "\n")
    # Do not echo the full token back (it is a credential).
    masked = token[:3] + "…" if len(token) > 3 else "…"
    print(f"✅ BREEZE_SESSION_TOKEN updated in .env ({masked}).")
    return True


def run_bot():
    from bot.trader import IntradayTrader
    from bot.logger import get_logger
    log = get_logger()
    try:
        trader = IntradayTrader(cfg)
        trader.run()
    except Exception as e:
        log.error(f"Fatal: {e}", exc_info=True)


def show_status():
    from bot.risk import IntradayRiskManager
    from bot.exchange import IntradayExchange
    from bot.logger import get_logger

    log = get_logger()
    exchange = IntradayExchange(paper_cfg=cfg.get("paper") or cfg.get("backtest"))
    risk = IntradayRiskManager(cfg["risk"], cfg.get("market"))

    equity = exchange.get_equity()
    status = risk.status()

    log.info("\n── Intraday Status ─────────────────────")
    log.info(f"  Equity: ₹{equity:,.2f}")
    log.info(f"  Session date: {status['date'] or 'not started'}")
    log.info(f"  Session P&L: ₹{status['current_pnl']:+,.2f} ({status['pnl_pct']:+.2f}%)")
    log.info(f"  Entries: {status['entries_today']}/{cfg['risk']['max_daily_trades']}")
    log.info(f"  Consecutive losses: {status['consecutive_losses']}")
    log.info(f"  Halted: {status['halted']} {status['halt_reason'] or ''}")
    log.info(f"  Mode: {'PAPER' if exchange.paper else 'LIVE'}")


def show_journal():
    from bot.trader import IntradayTrader
    trader = IntradayTrader(cfg)
    trader.print_journal()


def reset_halt():
    from bot.risk import IntradayRiskManager
    from bot.logger import get_logger
    log = get_logger()
    risk = IntradayRiskManager(cfg["risk"], cfg.get("market"))
    risk.reset_halt()
    log.info("✅ Risk halt cleared.")


def close_paper_positions():
    """
    Close any open PAPER positions so the bot can start again.

    After a crash or a failed square-off the paper book can be left with open
    positions, and the bot refuses to start until they are reconciled. This
    sells them at the current price (or flat at entry if no price is available)
    so the cash is accounted for, then records each close in the journal.
    """
    import json
    from pathlib import Path
    from bot.exchange import IntradayExchange
    from bot.logger import get_logger
    from bot.store import TradeStore
    from bot.trader import IntradayTrader, now_ist
    log = get_logger()
    exchange = IntradayExchange(paper_cfg=cfg.get("paper") or cfg.get("backtest"))
    if not exchange.paper:
        log.error("BREEZE_PAPER is not true; this command only touches the paper book.")
        return
    results = exchange.force_close_paper_positions()
    if not results:
        log.info("No open paper positions.")
        return
    path = Path(IntradayTrader.JOURNAL_FILE)
    journal = json.load(open(path)) if path.exists() else []
    store = None
    try:
        store = TradeStore()
    except Exception:
        pass
    for r in results:
        if r.get("status") != "FILLED":
            log.error(f"  {r['symbol']}: {r.get('error', 'not closed')}")
            continue
        row = {
            "date": now_ist().strftime("%Y-%m-%d"), "symbol": r["symbol"],
            "strategy": "MANUAL", "entry_price": None, "exit_price": r["fill_price"],
            "qty": r.get("qty"), "pnl": r.get("pnl", 0.0), "pnl_pct": None,
            "fees": r.get("fees", 0.0), "reason": f"manual_close ({r['note']})",
            "entry_time": None, "exit_time": now_ist().isoformat(), "holding_mins": None,
        }
        journal.append(row)
        if store is not None:
            try:
                store.append_trade(row)
            except Exception:
                pass
        log.info(f"  ✅ closed {r['symbol']} x{r.get('qty')} @ ₹{r['fill_price']:.2f} "
                 f"pnl=₹{r.get('pnl', 0):+,.2f} ({r['note']})")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(journal, indent=2))
    tmp.replace(path)
    log.info("Paper book is flat; the bot can start again.")


def import_journal():
    """Backfill logs/trade_journal.json into the SQLite dashboard store."""
    import json
    from pathlib import Path
    from bot.store import TradeStore
    from bot.logger import get_logger
    log = get_logger()
    path = Path("logs/trade_journal.json")
    if not path.exists():
        log.info("No logs/trade_journal.json to import.")
        return
    trades = json.load(open(path))
    if not isinstance(trades, list):
        log.error("trade_journal.json is not a list; aborting import.")
        return
    inserted = TradeStore().import_trades(trades)
    log.info(f"✅ Imported {inserted} new trade(s) into logs/trading.db "
             f"({len(trades)} in journal). Dates now appear in the dashboard date picker.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Intraday Trading Bot")
    parser.add_argument("--session", action="store_true", help="Print login URL")
    parser.add_argument("--status", action="store_true", help="Show today's status")
    parser.add_argument("--journal", action="store_true", help="Show trade journal")
    parser.add_argument("--reset-halt", action="store_true", help="Clear risk halt")
    parser.add_argument("--import-journal", action="store_true",
                        help="Backfill trade_journal.json into the dashboard DB")
    parser.add_argument("--close-paper-positions", action="store_true",
                        help="Close open PAPER positions left by a crash so the bot can restart")
    parser.add_argument("--set-token", metavar="VALUE",
                        help="Write today's Breeze session token into .env")
    parser.add_argument("--start", action="store_true",
                        help="With --set-token: start the bot after saving the token")
    args = parser.parse_args()

    if args.session:
        print_session_url()
    elif args.status:
        show_status()
    elif args.journal:
        show_journal()
    elif args.reset_halt:
        reset_halt()
    elif args.import_journal:
        import_journal()
    elif args.close_paper_positions:
        close_paper_positions()
    elif args.set_token:
        ok = set_token(args.set_token)
        if ok and args.start:
            # Reload env so the just-written token is picked up by this process.
            load_dotenv(override=True)
            run_bot()
    else:
        run_bot()
