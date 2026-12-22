# Trader bot: notes for Claude Code

Paper-trading bot (testing phase: no broker, no real money) with a Next.js dashboard and a FastAPI backend.
Owner: Ansh. Replies in Hinglish, direct and candid.

## On the VPS (Debian, user `claudeops`)

- Code and data: `/opt/trader` (read-only for you). Bot data: `/opt/trader/trader/`
  - `live/log.txt` runner log, `live/decisions.jsonl` every candidate and why it was traded or skipped,
    `live/state.json`, `paper/ledger.json` paper accounts and trades, `live/auto_config.json` crypto rules.
- ML-only since 15 Dec 2026: `trader-ml-shadow` (`ml_shadow/`) is the only thing that analyses and paper-trades
  (internal simulator, `trader/live/ml/`, no broker orders). `trader-runner` (live.py scanners/agents) and
  `trader-pov` are installed but disabled by `deploy/update.sh`.
- `trader-ml-event` (`ml_shadow/event_h60.py`, since 16 Dec 2026): forward paper test of the frozen intraday v1.2
  "event days h60" model (`ml_shadow/registry/event_h60_v1/model.json`, pure-Python scorer). Separate ledger in
  `trader/live/ml/event_h60/`, dashboard tab "Event h60", API `/api/py/ml/event`. Simulated only; the ML kill switch
  and pause stop its new entries too. Its offline dev result was FAIL (t 1.76 < 2.3), so this is a test, not a
  strategy: do not retune it on the forward data.
- `trader-ml-futures` (`ml_shadow/futures_macro.py`, since 17 Dec 2026): forward paper test of the frozen futures v2
  `macro_830` rule (ES/NQ/ZN, follow a >= 8x-usual 08:30-08:35 ET move until 09:30; dev FAIL t 1.09, so a test, not a
  strategy). Data: Databento historical HTTP (GLBX.MDP3 1m), key `DATABENTO_API_KEY` in `/etc/trader/trader.env`
  (owner adds it; never read or print it), each request priced first, $0.50/request and $5/month caps. Ledger
  `trader/live/ml/futures_macro/`, tab "Futures 8:30", API `/api/py/ml/futures`. Paper only: Indian residents may not
  trade foreign futures (LRS).
- `trader-ml-india` (`ml_shadow/india_orb.py`, since 18 Dec 2026): forward paper test of the frozen India index v1 `orb`
  rule (Nifty 50 / Bank Nifty 5m index bars from Kite, k = 0.25, follow the 09:15-09:30 range breakout until 15:20;
  dev FAIL t -0.84, gross +4.8 bp < ~7 bp cost, so a test, not a strategy). Evaluated after 15:30 IST; needs the day's
  Zerodha login on the dashboard (India ORB tab, "Zerodha login" panel; catches up 5 days). Ledger `trader/live/ml/india_orb/`, tab "India ORB",
  API `/api/py/ml/india`, also in the Compare tab. Do not retune it on forward data.
- `trader-india-recorder` (`ml_shadow/india_recorder.py`, since 19 Dec 2026): data only. During the NSE session, every
  5 minutes, a Kite /quote snapshot of the Nifty / Bank Nifty option chain (2 nearest expiries, strikes +-6% of spot),
  futures and indices (LTP, volume, OI, buy/sell qty, 5-level depth); after 15:40 IST, futures 1m candles with OI.
  Files `trader/live/ml/india_rec/<date>/` (never in git). Needs the day's Zerodha login; chain snapshots of a day
  without a login are lost (futures 1m are caught up 5 days).
- `trader-india-ticks` (`ml_shadow/india_tick_recorder.py`, since 20 Dec 2026): data only. Kite WebSocket full-mode
  ticks (LTP, last qty, volume, buy/sell qty, OI, 5-level depth) of the current + next NIFTY / BANKNIFTY futures,
  NIFTY 50, NIFTY BANK and INDIA VIX, 09:00-15:35 IST, to `trader/live/ml/india_ticks/<date>/ticks.jsonl.gz`
  (never in git) for later order-flow / footprint research. Needs the day's Zerodha login.
  Also writes `heat.json` (per-minute order-book heatmap) and `absorption.json` (frozen absorption detector
  `ml_shadow/india_absorption.py`, data only; test pre-registered in `docs/research/india_absorption_v1.md`, run it
  only after >= 40 recorded sessions; do not tune the detector on recorded data).
- Services: `trader-runner` (live.py, disabled), `trader-api` (FastAPI on 127.0.0.1:8000), `trader-web` (Next.js :3000),
  `trader-ticker` (Zerodha prices), `trader-crypto-ticker` (Coinbase public crypto prices, no API key),
  `trader-us-ticker` (Alpaca IEX US prices, paper key, data only), `trader-pov` (hourly 1h/4h/D/W/M v4
  direction per chart, `live/pov.json`, display only).
  - status: `systemctl status trader-runner`, logs: `journalctl -u trader-runner -n 100 --no-pager`
  - restart (allowed via sudo): `sudo systemctl restart trader-runner` (or trader-api / trader-web)
- API without password from inside the VPS: `curl -s localhost:8000/api/py/health`,
  `/api/py/ops/system`, `/api/py/ops/performance`, `/api/py/snapshot`.
- Never read or print `/etc/trader/trader.env` (dashboard password) or any key.

## Rules

- Do not change files in `/opt/trader`: every deploy (`deploy/update.sh`) replaces them. Code changes go to
  GitHub (`Voyzer10/claude-trading-bot`): branch -> PR -> CI -> merge -> auto-deploy to the VPS.
- Never merge into `main` yourself: push the branch, open the PR, get CI green and give the owner the link.
  The owner merges (a merge to `main` auto-deploys to the VPS). Owner, 16 Dec 2026.
- Strategy changes need a backtest first (`research.py`, or the dashboard's Backtest section). Report the
  out-of-sample numbers, not the in-sample ones. Do not loosen filters just to get more trades.
- Paper trading only for now; going live needs the checklist in README ("Before real money").

## Layout

`live.py` runner · `paper.py` paper engine · `scan_crypto.py` / `scan_nse.py` scanners ·
`auto_crypto.py` / `auto_nse.py` / `auto_fno.py` / `auto_us.py` agents · `research.py` backtests ·
`api/index.py` + `api/_ops.py` backend · `app/`, `components/`, `lib/` dashboard · `deploy/` VPS scripts ·
`.github/workflows/` CI and deploy.
