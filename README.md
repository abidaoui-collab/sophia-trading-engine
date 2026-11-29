# Sophia Cloud v0.5 — private read-only journal API

Replace `app/main.py` in the existing GitHub repository with this file. Retain the existing Dockerfile and requirements.txt (`psycopg` must be installed). Commit to `main`; Railway redeploys.

Railway environment variables:
- `SOPHIA_ENGINE_MODE=MONITOR_ONLY`
- `SOPHIA_DATABASE_URL` (already configured)
- `SOPHIA_JOURNAL_API_TOKEN` (random secret, at least 32 characters; set privately in Railway)

Public `/health` and `/api/engine/status` remain available. `/api/journal` and `/api/account/overview` require `Authorization: Bearer <token>` and never return passwords. Missing/invalid token fails closed.

Do **not** place the token in client-side JavaScript or GitHub. A future Vercel server-side proxy must handle authentication and access controls before exposing journal data to a browser.

Order endpoints remain disabled. Trade #17's invalid fill is still included in unadjusted gross P&L.

## Stage 2 paper pilot
Paper only; no exchange client or credentials exist. Tests: `TEST_PG_URL=<postgres url> python -m unittest discover -s tests -t . -v` (SQLite always; Postgres tests use throwaway schemas).
Modes: `MONITOR_ONLY` (default, read-only API) and `PAPER_PILOT` (needs `SOPHIA_PAPER_ORDERS_ENABLED=true`, `SOPHIA_DATABASE_URL`, `SOPHIA_PILOT_SCHEMA`; refuses to start if `SOPHIA_REAL_ORDERS_ENABLED` is true). State is in the isolated Postgres schema `SOPHIA_PILOT_SCHEMA`.
Rules: equity $1000, 1x (notional <= equity), initial stop 4% from entry (stored in `initial_stop`, never modified), size so fee-aware planned risk <= 4% of equity; gaps through the stop are not capped. The working stop trails the best price by 1.5% from fill (tightens only, so it replaces the 4% stop as soon as the position fills); after the opposite last-completed-4H BB is touched it trails 0.75%; once price crosses beyond that band it trails 0.35%. Pending limits expire after `SOPHIA_PENDING_EXPIRY_MINUTES` (5, 15, 30, 60 or 90; default 30).
Signal (closed 4H candles): LONG = setup low <= lower BB(20,2); RSI14 <= 30 in at least one of the last `rsi_lookback` (5) completed candles; RSI14 and RSI-SMA14 each rise two successive candles; setup is a hammer (lower wick >= 2x body, upper wick <= body); confirmation candle is bullish and closes above the setup high. SHORT mirrored (RSI >= 70, falling twice, shooting star, close below setup low). Wick ratio 2 and lookback 5 are my assumptions.
Acceptance: `SOPHIA_ACCEPTANCE=run` on the pilot runs `app/acceptance.py` once at boot in throwaway `sophia_accept_*` schemas (never the pilot schema) and logs `ACCEPTANCE_RESULT`; the next boot completes the cross-restart recovery check.
CI workflow staged at ci/github-actions-ci.yml; copy to .github/workflows/ci.yml (my token lacks the workflows permission).

## Stage 3 phase 3.1: WebSocket price monitor (`app/feed.py`)
The pilot (`SOPHIA_FEED_MODE=ws`, default; `rest` restores the old polling) reads public Binance ETHUSDT trades (`SOPHIA_FEED_STALE_SECONDS`, default 15). Trades are deduped by id; the ordered local price extremes since the last 5s monitor tick are replayed into the unchanged engine tick, so an intrabar touch/cross of the last completed 4H band is not missed. Reconnect backoff 1,2,4..30s (reset after a healthy connection); a silent socket (30s) is forced to reconnect. Stale/no feed or a band reference older than one 4H candle + 10 min => the pilot does not act (state FEED_STALE / FEED_NO_DATA / BAND_REFERENCE_STALE); open positions are not stopped or filled on a stale price. Entry/exit semantics are unchanged.
