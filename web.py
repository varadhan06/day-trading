"""
Live dashboard for the trading bot.

Serves a single self-contained HTML page that polls JSON endpoints backed by the
SQLite store (logs/trading.db) the bot writes. The dashboard never places or
cancels orders. It does have two gated write actions, both on the /token page
and both requiring DASHBOARD_TOKEN:
  - POST /api/set-token   verifies a Breeze session token against the broker and
                          writes it to .env (this is a broker call)
  - POST /api/start-bot   launches `uv run run.py`, and only if BREEZE_PAPER=true
Everything else is read-only.

Run alongside the bot:
    uv run run.py        # the bot (writes the DB)
    uv run web.py        # this dashboard (reads the DB) → http://127.0.0.1:5000

SECURITY (two tiers):
  - Default: binds to 127.0.0.1 only (localhost). Safe for local use / SSH tunnel.
  - VPN access: run with --host 0.0.0.0 so a device on your private VPN can reach
    it by the Pi's IP. When binding beyond localhost you SHOULD set a token:
      * Set DASHBOARD_TOKEN=<long-random-secret> in .env.
      * First visit with ?token=<secret> — the dashboard sets a cookie, then you
        browse normally. Missing/wrong token → HTTP 401 (page AND /api/*).
      * If DASHBOARD_TOKEN is unset, the dashboard is open (preserves localhost
        use) — do NOT bind to 0.0.0.0 without a token unless behind a trusted VPN.
  Even with a token, this is HTTP with a single shared secret — only expose it
  over a trusted private network (VPN). NEVER port-forward it to the public
  internet without real auth + TLS.
"""

import argparse
import hmac
import os
import subprocess
from datetime import datetime, timedelta, timezone

from flask import (Flask, jsonify, make_response, redirect, render_template_string,
                   request)

from bot.store import TradeStore

# Load .env so DASHBOARD_TOKEN and Breeze creds are available. web.py historically
# did NOT do this and relied on the token being in the process environment, which
# meant DASHBOARD_TOKEN from .env was silently ignored (auth effectively disabled).
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

IST = timezone(timedelta(hours=5, minutes=30))

app = Flask(__name__)
store = TradeStore()

# Optional shared-secret auth. When DASHBOARD_TOKEN is set (recommended whenever
# binding beyond localhost), every request must present it via ?token= or the
# auth cookie. When unset, the dashboard is open (localhost/dev convenience).
DASHBOARD_TOKEN = os.getenv("DASHBOARD_TOKEN", "").strip()
_COOKIE_NAME = "dash_auth"


def _token_ok(value: str) -> bool:
    """Constant-time compare to avoid timing leaks on the secret."""
    if not value:
        return False
    return hmac.compare_digest(value, DASHBOARD_TOKEN)


@app.before_request
def _require_token():
    """
    Gate every request when DASHBOARD_TOKEN is configured.

    Precedence: a correct ?token= query param authenticates AND sets a cookie
    (so subsequent requests need no query string); otherwise a valid existing
    cookie is accepted; otherwise 401. No-op when DASHBOARD_TOKEN is unset.
    """
    if not DASHBOARD_TOKEN:
        return None  # auth disabled (open) — localhost/dev use

    # 1) Query param: authenticate and persist via cookie, then redirect so the
    #    secret doesn't linger in the address bar / history on refresh.
    q = request.args.get("token")
    if q is not None:
        if _token_ok(q):
            from urllib.parse import urlencode
            args = {k: v for k, v in request.args.items() if k != "token"}
            target = request.path + (f"?{urlencode(args)}" if args else "")
            resp = redirect(target)
            # Session cookie (cleared when browser closes). httponly: not readable by JS.
            resp.set_cookie(_COOKIE_NAME, DASHBOARD_TOKEN, httponly=True, samesite="Lax")
            return resp
        return _unauthorized()

    # 2) Existing cookie.
    if _token_ok(request.cookies.get(_COOKIE_NAME, "")):
        return None

    return _unauthorized()


def _unauthorized():
    resp = make_response(
        jsonify({"error": "unauthorized",
                 "hint": "append ?token=<DASHBOARD_TOKEN> once to authenticate"}),
        401,
    )
    return resp


def _today() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


PAGE = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Intraday Bot — Live</title>
  <style>
    :root { color-scheme: dark; }
    body { font-family: -apple-system, Segoe UI, Roboto, sans-serif;
           margin: 0; background: #0f1115; color: #e6e6e6; }
    header { padding: 14px 20px; background: #171a21; border-bottom: 1px solid #262a33;
             display: flex; align-items: center; gap: 16px; }
    header h1 { font-size: 16px; margin: 0; font-weight: 600; }
    .pill { padding: 2px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; }
    .pill.paper { background: #1d3a5f; color: #8ec5ff; }
    .pill.live { background: #5f1d1d; color: #ff9a9a; }
    .pill.halt { background: #5f1d1d; color: #ff9a9a; }
    .pill.ok   { background: #1d4d2b; color: #8dffa8; }
    .pill.muted { background: #2a2f3a; color: #8a92a6; }
    .muted { color: #8a92a6; font-size: 12px; }
    main { padding: 20px; max-width: 1000px; margin: 0 auto; }
    .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
             gap: 12px; margin-bottom: 20px; }
    .card { background: #171a21; border: 1px solid #262a33; border-radius: 10px; padding: 14px; }
    .card .label { font-size: 12px; color: #8a92a6; }
    .card .value { font-size: 22px; font-weight: 700; margin-top: 4px; }
    .pos { color: #8dffa8; } .neg { color: #ff9a9a; }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid #262a33; }
    th { color: #8a92a6; font-weight: 600; }
    h2 { font-size: 14px; margin: 24px 0 8px; }
    .trades-head { display: flex; align-items: center; gap: 12px; margin: 24px 0 8px; }
    .trades-head h2 { margin: 0; }
    select { background: #171a21; color: #e6e6e6; border: 1px solid #262a33;
             border-radius: 6px; padding: 4px 8px; font-size: 13px; }
    .empty { color: #8a92a6; padding: 12px; }
  </style>
</head>
<body>
  <header>
    <h1>Intraday Trading Bot</h1>
    <span id="mode" class="pill paper">—</span>
    <span id="halt" class="pill ok">running</span>
    <span class="muted" id="updated">waiting for data…</span>
    <a href="/token" style="margin-left:auto;color:#8ec5ff;font-size:13px;text-decoration:none">⚙ Token</a>
  </header>
  <main>
    <div class="cards">
      <div class="card"><div class="label">Equity</div><div class="value" id="equity">—</div></div>
      <div class="card"><div class="label">Realized P&L</div><div class="value" id="pnl">—</div></div>
      <div class="card"><div class="label">Entries</div><div class="value" id="entries">—</div></div>
      <div class="card"><div class="label">Consec. losses</div><div class="value" id="closs">—</div></div>
      <div class="card"><div class="label">Ticks</div><div class="value" id="ticks">—</div></div>
    </div>

    <h2>Open positions</h2>
    <table><thead><tr><th>Symbol</th><th>Strategy</th><th>Qty</th><th>Entry</th>
      <th>Stop</th><th>Target</th><th></th></tr></thead>
      <tbody id="positions"><tr><td class="empty" colspan="7">—</td></tr></tbody>
    </table>

    <div class="trades-head">
      <h2>Trades</h2>
      <select id="dateSel" title="Select trading day">
        <option value="__today__">Today</option>
        <option value="all">All history</option>
      </select>
      <span class="muted" id="daySummary"></span>
    </div>
    <table><thead><tr><th>Date</th><th>Symbol</th><th>Strategy</th><th>Entry→Exit</th><th>Qty</th>
      <th>P&L</th><th>Reason</th><th>Held</th></tr></thead>
      <tbody id="trades"><tr><td class="empty" colspan="8">—</td></tr></tbody>
    </table>
  </main>

  <script>
    const inr = n => (n == null ? "—" : "₹" + Number(n).toLocaleString("en-IN",
                       {minimumFractionDigits: 2, maximumFractionDigits: 2}));
    const cls = n => (n > 0 ? "pos" : n < 0 ? "neg" : "");

    const sel = document.getElementById("dateSel");
    let knownDates = [];

    // Resolve the dropdown value to an actual ?date= argument.
    // "__today__" follows the live day; "all" = full history; else a fixed date.
    function selectedDateParam(today) {
      const v = sel.value;
      if (v === "__today__") return today;
      return v;  // "all" or a specific YYYY-MM-DD
    }

    async function loadDates() {
      try {
        const d = await fetch("/api/dates").then(r => r.json());
        const today = d.today;
        // Rebuild options only if the set of dates changed (avoid clobbering selection).
        const incoming = (d.dates || []);
        if (JSON.stringify(incoming) === JSON.stringify(knownDates)) return;
        knownDates = incoming;
        const current = sel.value;
        sel.innerHTML =
          `<option value="__today__">Today (${today})</option>` +
          `<option value="all">All history</option>` +
          incoming.filter(x => x !== today)
                  .map(x => `<option value="${x}">${x}</option>`).join("");
        // Restore prior selection if still valid.
        if ([...sel.options].some(o => o.value === current)) sel.value = current;
      } catch (e) { /* ignore */ }
    }

    async function refresh() {
      try {
        const s = await fetch("/api/status").then(r => r.json());
        renderStatus(s);
        const today = (s && s.date) ? s.date : new Date().toISOString().slice(0, 10);
        const param = selectedDateParam(today);
        const t = await fetch("/api/trades?date=" + encodeURIComponent(param))
                        .then(r => r.json());
        renderTrades(t.trades || [], t.summary, param === "all");
      } catch (e) { /* keep last view on transient error */ }
    }

    function renderStatus(s) {
      if (!s || s.empty) { document.getElementById("updated").textContent =
          "no session data yet"; return; }
      const mode = document.getElementById("mode");
      mode.textContent = s.mode || "—";
      mode.className = "pill " + ((s.mode === "LIVE") ? "live" : "paper");
      const halt = document.getElementById("halt");
      // Priority: HALTED (risk stop) > running (process alive) > stopped.
      if (s.halted) {
        halt.textContent = "HALTED: " + (s.halt_reason || "");
        halt.className = "pill halt";
      } else if (s.process_running) {
        halt.textContent = "running";
        halt.className = "pill ok";
      } else {
        halt.textContent = "stopped";
        halt.className = "pill muted";
      }
      document.getElementById("equity").textContent = inr(s.equity);
      const pnl = document.getElementById("pnl");
      pnl.textContent = inr(s.realized_pnl) + " (" +
          (s.pnl_pct >= 0 ? "+" : "") + Number(s.pnl_pct || 0).toFixed(2) + "%)";
      pnl.className = "value " + cls(s.realized_pnl);
      document.getElementById("entries").textContent =
          (s.entries_today ?? "—") + " / " + (s.max_daily_trades ?? "—");
      document.getElementById("closs").textContent = s.consecutive_losses ?? "—";
      document.getElementById("ticks").textContent = s.tick_count ?? "—";
      document.getElementById("updated").textContent =
          "updated " + (s.updated_at || "").replace("T", " ").slice(0, 19);

      const pos = s.open_positions || [];
      const pb = document.getElementById("positions");
      pb.innerHTML = pos.length ? pos.map(p => `<tr>
          <td>${p.symbol}${p.desync ? " ⚠" : ""}</td><td>${p.strategy || ""}</td>
          <td>${p.qty}</td><td>${inr(p.entry_price)}</td>
          <td>${inr(p.stop_loss)}</td><td>${inr(p.target)}</td><td></td></tr>`).join("")
        : `<tr><td class="empty" colspan="7">No open positions</td></tr>`;
    }

    function renderTrades(trades, summary, isAll) {
      const sumEl = document.getElementById("daySummary");
      if (summary && summary.trades > 0) {
        sumEl.innerHTML = `${summary.trades} trades · ` +
          `<span class="${cls(summary.total_pnl)}">${inr(summary.total_pnl)}</span> · ` +
          `${summary.wins}W/${summary.losses}L · ` +
          `best ${inr(summary.best)} · worst ${inr(summary.worst)}`;
      } else if (isAll) {
        const total = trades.reduce((a, t) => a + (t.pnl || 0), 0);
        sumEl.innerHTML = trades.length
          ? `${trades.length} trades · <span class="${cls(total)}">${inr(total)}</span> (all history)`
          : "";
      } else {
        sumEl.textContent = "";
      }

      const tb = document.getElementById("trades");
      tb.innerHTML = trades.length ? trades.map(t => `<tr>
          <td class="muted">${t.date || ""}</td>
          <td>${t.symbol}</td><td>${t.strategy || ""}</td>
          <td>${inr(t.entry_price)} → ${inr(t.exit_price)}</td><td>${t.qty}</td>
          <td class="${cls(t.pnl)}">${inr(t.pnl)}</td>
          <td>${t.reason || ""}</td><td>${t.holding_mins ?? ""}m</td></tr>`).join("")
        : `<tr><td class="empty" colspan="8">No trades</td></tr>`;
    }

    sel.addEventListener("change", refresh);
    loadDates();
    refresh();
    setInterval(() => { loadDates(); refresh(); }, 3000);
  </script>
</body>
</html>
"""


@app.route("/")
def index():
    return render_template_string(PAGE)


@app.route("/api/status")
def api_status():
    state = store.get_live_state()
    if state is None:
        return jsonify({"empty": True, "process_running": _bot_running()})
    # Add authoritative process liveness so the UI pill reflects reality, not
    # just the saved 'halted' flag (which can read "running" for a dead bot).
    state["process_running"] = _bot_running()
    return jsonify(state)


@app.route("/api/dates")
def api_dates():
    return jsonify({"today": _today(), "dates": store.get_trade_dates()})


@app.route("/api/trades")
def api_trades():
    # Default to today; allow ?date=YYYY-MM-DD or ?date=all.
    date = request.args.get("date", _today())
    is_all = date == "all"
    trades = store.get_trades(None if is_all else date)
    summary = None if is_all else store.day_summary(date)
    return jsonify({"date": date, "trades": trades, "summary": summary})


# ─── Breeze token refresh (gated write; VPN + DASHBOARD_TOKEN only) ───────────
# Lets you refresh the daily Breeze session token from the browser (e.g. phone
# over VPN) instead of SSH. This is the ONLY write action in the dashboard.
#
# SECURITY — this project CAN place live orders, and the session token this
# writes is the same credential that authorizes order placement. The endpoint
# therefore: (1) requires DASHBOARD_TOKEN to be set and valid (inherited from
# the existing before_request auth, plus an explicit refusal if unset), (2)
# verifies the token against Breeze before saving, (3) writes ONLY
# BREEZE_SESSION_TOKEN to .env and never echoes it. It does NOT start the bot or
# place any order. Expose over a trusted private VPN only.

def _breeze_login_url() -> str:
    key = os.environ.get("BREEZE_API_KEY", "")
    return f"https://api.icicidirect.com/apiuser/login?api_key={key}"


def _verify_breeze_token(token: str):
    try:
        from breeze_connect import BreezeConnect
        api = BreezeConnect(api_key=os.environ.get("BREEZE_API_KEY", ""))
        api.generate_session(api_secret=os.environ.get("BREEZE_SECRET_KEY", ""),
                             session_token=token)
        return True, "token verified live"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def _write_session_token(token: str) -> None:
    """Write BREEZE_SESSION_TOKEN into .env (same approach as run.py set_token)."""
    from pathlib import Path
    env_path = Path(".env")
    lines = env_path.read_text().splitlines() if env_path.exists() else []
    key = "BREEZE_SESSION_TOKEN"
    for i, line in enumerate(lines):
        if line.strip().startswith(f"{key}="):
            lines[i] = f"{key}={token}"
            break
    else:
        lines.append(f"{key}={token}")
    env_path.write_text("\n".join(lines) + "\n")
    os.environ["BREEZE_SESSION_TOKEN"] = token


@app.route("/api/login-url")
def api_login_url():
    return jsonify({"login_url": _breeze_login_url()})


@app.route("/api/set-token", methods=["POST"])
def api_set_token():
    # Refuse outright if no dashboard secret is configured — do not allow an
    # unauthenticated credential write even in localhost-open mode, because this
    # project can place live orders.
    if not DASHBOARD_TOKEN:
        return make_response(jsonify({
            "ok": False,
            "error": "Refreshing the token via the web UI requires DASHBOARD_TOKEN "
                     "to be set in .env (this bot can place live orders). Use the CLI "
                     "(uv run run.py --set-token) instead, or set DASHBOARD_TOKEN."}), 403)
    data = request.get_json(silent=True) or {}
    token = str(data.get("token", "")).strip()
    if not token:
        return make_response(jsonify({"ok": False, "error": "empty token"}), 400)
    ok, msg = _verify_breeze_token(token)
    if not ok:
        return make_response(jsonify({"ok": False, "error": f"not saved — {msg}"}), 400)
    _write_session_token(token)
    return jsonify({"ok": True, "message": "token saved and verified live"})


# ─── Start the PAPER bot (gated; paper-mode-only by construction) ────────────
# Lets you start the intraday bot from the dashboard. SAFETY: this re-reads
# BREEZE_PAPER from .env at request time and REFUSES to start unless it is
# 'true'. It therefore can ONLY ever launch the paper bot, never a live-order
# bot — regardless of what the flag is later changed to. It also requires
# DASHBOARD_TOKEN (inherited) and refuses if a bot process is already running.
# Going LIVE remains a deliberate terminal action (uv run run.py), never a tap.

_bot_proc = None  # module-level handle to the launched paper-bot process


def _is_paper_mode() -> bool:
    """Re-read BREEZE_PAPER from .env fresh (do not trust process env cache)."""
    from pathlib import Path
    p = Path(".env")
    if not p.exists():
        return False
    for line in p.read_text().splitlines():
        line = line.strip()
        if line.startswith("BREEZE_PAPER="):
            return line.split("=", 1)[1].strip().lower() == "true"
    return False


_PID_FILE = "logs/bot.pid"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _bot_running() -> bool:
    """
    Is the bot process alive? The bot writes logs/bot.pid at startup and removes
    it on shutdown; checking that pid is authoritative regardless of how the bot
    was started. (The previous `pgrep -f run.py` matched any process whose
    command line contained "run.py", e.g. an editor with the file open.)
    """
    global _bot_proc
    try:
        from pathlib import Path
        p = Path(_PID_FILE)
        if p.exists():
            pid = int(p.read_text().strip() or 0)
            if pid > 0 and _pid_alive(pid):
                return True
    except Exception:
        pass
    return _bot_proc is not None and _bot_proc.poll() is None


@app.route("/api/bot-status")
def api_bot_status():
    return jsonify({"running": _bot_running(), "paper": _is_paper_mode()})


@app.route("/api/start-bot", methods=["POST"])
def api_start_bot():
    global _bot_proc
    if not DASHBOARD_TOKEN:
        return make_response(jsonify({
            "ok": False,
            "error": "Starting the bot via the web UI requires DASHBOARD_TOKEN."}), 403)
    # HARD GATE: refuse unless .env says paper mode, right now.
    if not _is_paper_mode():
        return make_response(jsonify({
            "ok": False,
            "error": "Refused: BREEZE_PAPER is not 'true'. The web UI will ONLY "
                     "start the PAPER bot. To run live, start it deliberately "
                     "from a terminal (uv run run.py)."}), 403)
    if _bot_running():
        return jsonify({"ok": True, "message": "paper bot already running"})
    # Launch run.py as a detached background process (same entrypoint as CLI).
    # Resolve uv from PATH first, then the per-user install location.
    import shutil
    uv_bin = shutil.which("uv") or os.path.expanduser("~/.local/bin/uv")
    if not os.path.exists(uv_bin):
        return make_response(jsonify({"ok": False, "error": "uv not found on PATH"}), 500)
    try:
        _bot_proc = subprocess.Popen(
            [uv_bin, "run", "run.py"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,  # detach from the Flask process group
        )
    except Exception as e:
        return make_response(jsonify({"ok": False, "error": f"launch failed: {e}"}), 500)
    return jsonify({"ok": True, "message": "paper bot started", "pid": _bot_proc.pid})


TOKEN_PAGE = """
<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Refresh Breeze Token — Day Trading</title>
<style>
 :root{color-scheme:dark;}
 body{font-family:-apple-system,Segoe UI,Roboto,sans-serif;margin:0;background:#0f1115;color:#e6e6e6}
 header{padding:14px 20px;background:#171a21;border-bottom:1px solid #262a33;display:flex;gap:14px;align-items:center}
 header h1{font-size:16px;margin:0}
 a{color:#8ec5ff}
 main{padding:20px;max-width:620px;margin:0 auto}
 ol{line-height:1.8}
 .warn{background:#5f1d1d;color:#ff9a9a;padding:8px 12px;border-radius:8px;font-size:13px;margin-bottom:14px}
 .box{background:#171a21;border:1px solid #262a33;border-radius:10px;padding:16px;margin-top:16px}
 input{width:100%;box-sizing:border-box;background:#0f1115;color:#e6e6e6;border:1px solid #262a33;border-radius:6px;padding:10px;font-size:15px}
 button{margin-top:12px;background:#1d3a5f;color:#8ec5ff;border:1px solid #2a4a73;border-radius:6px;padding:10px 18px;font-size:14px;font-weight:600;cursor:pointer}
 .msg{margin-top:14px;font-size:14px}.ok{color:#8dffa8}.err{color:#ff9a9a}.muted{color:#8a92a6;font-size:13px}
 .urlbox{word-break:break-all;background:#0f1115;border:1px solid #262a33;border-radius:6px;padding:10px;margin-top:8px;font-size:13px}
</style></head><body>
<header><h1>Refresh Breeze Session Token</h1><a href="/" style="margin-left:auto">← dashboard</a></header>
<main>
 <div class="warn">⚠️ Paper mode only via this page. The <b>Start paper bot</b>
  button below refuses to run unless BREEZE_PAPER=true. Going LIVE is a
  deliberate terminal action, never a web tap. VPN use only.</div>
 <p class="muted">The Breeze token expires daily. Refresh it here so the bot can
  authenticate.</p>
 <ol>
  <li>Open the ICICI login page and log in:
    <div class="urlbox" id="loginurl">loading…</div>
    <a id="loginlink" href="#" target="_blank" rel="noopener">→ open login page</a>
  </li>
  <li>Copy the <b>apisession</b> value from the redirected URL.</li>
  <li>Paste it below and save.</li>
 </ol>
 <div class="box">
  <input id="tok" type="text" placeholder="paste apisession value here" autocomplete="off">
  <button id="save">Save &amp; verify</button>
  <div class="msg" id="msg"></div>
 </div>

 <h2 style="font-size:14px;margin-top:28px">Paper bot</h2>
 <div class="box">
  <div class="muted" id="botstatus">checking…</div>
  <button id="startbot">Start paper bot</button>
  <div class="msg" id="botmsg"></div>
  <div class="muted" style="margin-top:8px">Only starts the bot when
   BREEZE_PAPER=true. To run live, start it from a terminal.</div>
 </div>
</main>
<script>
 async function loadBotStatus(){
  try{const d=await (await fetch('/api/bot-status')).json();
   const el=document.getElementById('botstatus');
   el.textContent=(d.running?'● running':'○ stopped')+
     '  ·  mode: '+(d.paper?'PAPER':'LIVE (web start disabled)');
   el.style.color=d.running?'#8dffa8':'#8a92a6';
   document.getElementById('startbot').disabled=!d.paper||d.running;
  }catch(e){}
 }
 document.getElementById('startbot').onclick=async()=>{
  const msg=document.getElementById('botmsg');
  msg.className='msg muted';msg.textContent='Starting…';
  try{
   const r=await fetch('/api/start-bot',{method:'POST'});
   const d=await r.json();
   if(d.ok){msg.className='msg ok';msg.textContent='✓ '+d.message;}
   else{msg.className='msg err';msg.textContent='✗ '+(d.error||'failed');}
   loadBotStatus();
  }catch(e){msg.className='msg err';msg.textContent='✗ '+e;}
 };
 async function loadUrl(){
  try{const d=await (await fetch('/api/login-url')).json();
   document.getElementById('loginurl').textContent=d.login_url;
   document.getElementById('loginlink').href=d.login_url;
  }catch(e){document.getElementById('loginurl').textContent='(error loading URL)';}
 }
 document.getElementById('save').onclick=async()=>{
  const tok=document.getElementById('tok').value.trim();
  const msg=document.getElementById('msg');
  if(!tok){msg.className='msg err';msg.textContent='Enter a token.';return;}
  msg.className='msg muted';msg.textContent='Verifying with Breeze…';
  try{
   const r=await fetch('/api/set-token',{method:'POST',
     headers:{'Content-Type':'application/json'},body:JSON.stringify({token:tok})});
   const d=await r.json();
   if(d.ok){msg.className='msg ok';msg.textContent='✓ '+d.message+'.';
     document.getElementById('tok').value='';}
   else{msg.className='msg err';msg.textContent='✗ '+(d.error||'failed');}
  }catch(e){msg.className='msg err';msg.textContent='✗ request failed: '+e;}
 };
 loadUrl(); loadBotStatus();
</script></body></html>
"""


@app.route("/token")
def token_page():
    return render_template_string(TOKEN_PAGE)


def main():
    parser = argparse.ArgumentParser(
        description="Intraday bot live dashboard (read-only except the gated /token page)")
    parser.add_argument("--port", type=int, default=5000, help="Port (default 5000)")
    parser.add_argument(
        "--host", default="127.0.0.1",
        help="Bind address. Default 127.0.0.1 (localhost only). Use 0.0.0.0 to "
             "allow access by the machine's IP over a trusted private VPN.")
    args = parser.parse_args()

    # Safety: warn loudly if exposing beyond loopback with no token set.
    loopback = args.host in ("127.0.0.1", "localhost", "::1")
    if not loopback and not DASHBOARD_TOKEN:
        print("⚠️  WARNING: binding to", args.host, "with NO DASHBOARD_TOKEN set —")
        print("   the dashboard (positions + P&L) is open to anyone who can reach")
        print("   this host on the network. Set DASHBOARD_TOKEN in .env, or bind to")
        print("   127.0.0.1 and use an SSH tunnel. Continuing anyway.")
    elif not loopback:
        print(f"Dashboard on {args.host}:{args.port} — token auth ENABLED. "
              f"First visit with ?token=<secret> to set the cookie.")

    app.run(host=args.host, port=args.port, debug=False)


if __name__ == "__main__":
    main()
