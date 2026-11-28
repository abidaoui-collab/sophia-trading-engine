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
Rules: equity $1000, 1x (notional <= equity), initial stop 4% from entry (immutable), size so fee-aware planned risk <= 4% of equity; gaps through the stop are not capped. After the opposite 4H BB is touched the stop trails 0.75% from the best price; once price crosses beyond the band it trails 0.35%; trailing only tightens. Pending limits expire after one 4H bar; no other cancel rule.
Signal (closed 4H candles, setup + confirmation): LONG = setup low <= lower BB(20,2); setup RSI14 <= 30; RSI14 <= its SMA14 on setup and above it on confirmation and rising; setup is a hammer (lower wick >= 2x body, upper wick <= body); confirmation is bullish and closes above setup high. SHORT mirrored (RSI >= 70, shooting star, close below setup low). RSI thresholds 30/70, wick ratio 2, and the cross-based reversal definition are my assumptions.
