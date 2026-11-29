# Raspberry Pi Deployment

Run the bot (paper mode) on a Pi and view the dashboard remotely — securely.

## TL;DR daily routine (this cannot be fully automated)

The Breeze session token **expires every night** and can only be refreshed by an
interactive ICICI browser login + OTP. There is **no API to mint a token**, so no
script/cron/systemd can do it for you. A human must log in each morning. The best
we can do is make applying the token one command.

Each trading morning:

1. On your **laptop**, get the login URL and log in:
   ```bash
   # (printed by the Pi, or build it yourself from your API key)
   uv run run.py --session
   ```
   Open the URL, log in + OTP. You land on a page like
   `https://127.0.0.1/?apisession=12345678` that fails to load
   (ERR_CONNECTION_REFUSED) — that is expected. The number after `apisession=`
   is your token.

2. Apply it to the Pi and start the bot in **one** SSH command:
   ```bash
   ssh pi@<pi-address> "cd day-trading && uv run run.py --set-token 12345678 --start"
   ```
   The bot runs the trading day and **stops itself at market close (15:30 IST)**.
   Repeat tomorrow.

> Note: to survive your SSH session disconnecting, wrap the start in `tmux`,
> `nohup`, or `systemd-run` (see "Keeping the bot alive" below).

## The dashboard runs 24/7 (no token needed)

`web.py` only reads the local SQLite DB — no broker connection, no token — so it
can run continuously as a systemd service.

```bash
# one-time install on the Pi
sudo cp deploy/daytrader-web.service /etc/systemd/system/
#   edit User= and the paths inside first to match your Pi
sudo systemctl daemon-reload
sudo systemctl enable --now daytrader-web
systemctl status daytrader-web
```

## Viewing the dashboard remotely

You have two access models. Pick ONE.

### Option 1 — Home VPN + token (reach it by the Pi's IP; good for mobile)

Best when SSH tunnelling from a phone is awkward. You connect your device to your
**home VPN**, then browse to the Pi's IP directly. Because the dashboard is no
longer localhost-only, a shared **token** gates access as a backstop to the VPN.

1. Generate a strong token and add it to `.env` on the Pi:
   ```bash
   echo "DASHBOARD_TOKEN=$(openssl rand -hex 24)" >> /home/pi/day-trading/.env
   grep DASHBOARD_TOKEN /home/pi/day-trading/.env   # copy the value
   ```
2. Run the dashboard bound to all interfaces (the provided systemd unit already
   does this — `--host 0.0.0.0`). Restart it so it picks up the new `.env`:
   ```bash
   sudo systemctl restart daytrader-web
   ```
3. On your phone (connected to the home VPN), visit **once** with the token:
   ```
   http://<pi-ip>:5000/?token=<the DASHBOARD_TOKEN value>
   ```
   The dashboard sets a cookie and redirects; afterwards just use
   `http://<pi-ip>:5000/` — the cookie remembers you. Any request without the
   token or cookie gets HTTP 401.

Security notes:
- The token is a single shared secret over HTTP — fine **inside** the encrypted
  VPN, and a safety net if the VPN is ever misconfigured. It is NOT real
  per-user auth and NOT a substitute for TLS on an exposed service.
- **NEVER port-forward port 5000 (or 22) to the public internet.** Access must
  be via the VPN only. If the Pi is internet-exposed, a shared token over HTTP
  is not enough — stop and add real auth + TLS first.
- If `DASHBOARD_TOKEN` is unset while bound to `0.0.0.0`, the dashboard is OPEN;
  `web.py` prints a warning on startup. Always set the token for VPN access.

### Option 2 — SSH tunnel (localhost-only bind; strongest, no token needed)

Keep the dashboard on `127.0.0.1` (change the unit's ExecStart to drop `--host`)
and forward it over SSH from your laptop:

```bash
ssh -L 5000:127.0.0.1:5000 pi@<pi-address>
# then open http://localhost:5000 on your laptop
```

This exposes nothing on the network and needs no token — but tunnelling from a
phone is fiddly, which is why Option 1 exists.

## Keeping the bot alive across SSH disconnects

Pick one:

- **tmux (simplest):**
  ```bash
  ssh pi@<pi-address>
  tmux new -s bot
  cd day-trading && uv run run.py --set-token 12345678 --start
  # detach: Ctrl-b then d.  Reattach later: tmux attach -t bot
  ```
- **systemd-run (one-shot, transient):**
  ```bash
  ssh pi@<pi-address> \
    "cd day-trading && systemd-run --user --unit daytrader-run \
     uv run run.py --set-token 12345678 --start"
  ```

### Why there is no always-on bot service

The bot `break`s and exits at 15:30 IST by design. A systemd service with
`Restart=always` would immediately relaunch it, hit "market closed", exit, and
loop all evening. So the bot is started per-day (after the token refresh), not
run as a persistent service. Only the **dashboard** is a persistent service.

An optional `systemd timer` could auto-start the bot at ~09:00 IST on weekdays,
but it would start with a **stale token** unless you had already refreshed it —
so it saves little over the one-command morning start above. Skip it unless you
have a token-automation story.

## Pi gotchas

- **Use 64-bit Raspberry Pi OS** — numpy/pandas wheels install cleanly on ARM64;
  32-bit is painful.
- **Correct clock/timezone (NTP)** — the bot's IST market-hours logic depends on
  an accurate system clock.
- **SSL just works on home networks** — the earlier `CERTIFICATE_VERIFY_FAILED`
  error was a corporate TLS-inspecting proxy, not the bot. A Pi on your home LAN
  has no such proxy, so certifi verifies normally.
- **Still paper mode** — `BREEZE_PAPER=true`. Live trading remains blocked by
  Breeze's API margin restriction regardless of where the bot runs.
