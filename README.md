# Sophia Cloud v0.5 — private read-only journal API

Replace `app/main.py` in the existing GitHub repository with this file. Retain the existing Dockerfile and requirements.txt (`psycopg` must be installed). Commit to `main`; Railway redeploys.

Railway environment variables:
- `SOPHIA_ENGINE_MODE=MONITOR_ONLY`
- `SOPHIA_DATABASE_URL` (already configured)
- `SOPHIA_JOURNAL_API_TOKEN` (random secret, at least 32 characters; set privately in Railway)

Public `/health` and `/api/engine/status` remain available. `/api/journal` and `/api/account/overview` require `Authorization: Bearer <token>` and never return passwords. Missing/invalid token fails closed.

Do **not** place the token in client-side JavaScript or GitHub. A future Vercel server-side proxy must handle authentication and access controls before exposing journal data to a browser.

Order endpoints remain disabled. Trade #17's invalid fill is still included in unadjusted gross P&L.

## Stage 2 paper engine (`app/engine.py`, `app/strategy.py`)
Paper only; no exchange client or credentials exist in this code. Run `python -m unittest discover -s tests -t . -v`.
Assumptions to confirm: 0.75% = touch tolerance around a band (entry and opposite-band exit); 0.35% = a 4H close beyond the entry band cancels the pending signal; initial stop 1.5% from entry; fee 0.05%/side; trailing 1.5% only tightens, `initial_stop` is stored and never modified.
NOT yet wired into `app/main.py` (service still MONITOR_ONLY); persistence is SQLite and needs a durable volume or a Postgres store before a hosted run.
