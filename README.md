# Sophia paper trading engine

**Windows Docker evaluation:** [start the standalone local V12.2 paper desk](windows/README.md). Use those instructions, not the historical Railway deployment instructions below. Do not merge or deploy this branch to evaluate it.

Current release: [V12 workstation, paper risk model, observation coverage and master backlog](V12.md). Earlier sections below describe their respective releases.

## Sophia Cloud v0.5 — private read-only journal API (historical)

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
CI template: `ci/github-actions-ci.yml`. Install test dependencies with `pip install -r requirements-test.txt`.

## Stage 3 phase 3.1: WebSocket price monitor (`app/feed.py`)
The pilot (`SOPHIA_FEED_MODE=ws`, default; `rest` restores the old polling) reads public Binance ETHUSDT trades (`SOPHIA_FEED_STALE_SECONDS`, default 15). Trades are deduped by id; the ordered local price extremes since the last 5s monitor tick are replayed into the unchanged engine tick, so an intrabar touch/cross of the last completed 4H band is not missed. Reconnect backoff 1,2,4..30s (reset after a healthy connection); a silent socket (30s) is forced to reconnect. Stale/no feed or a band reference older than one 4H candle + 10 min => the pilot does not act (state FEED_STALE / FEED_NO_DATA / BAND_REFERENCE_STALE); open positions are not stopped or filled on a stale price. Entry/exit semantics are unchanged.

## V11.1 confirmed paper execution

The Speedy-style workflow is an equivalent built on Sophia's V11 planner, not a port of the unavailable Speedy source. Drag or enter the draft, choose side, order type and exit policy, then **Review paper trade** on the chart or **Review paper plan** in the console. Neither places an order. Only the operator can explicitly confirm the session-bound 30-second server preview. Editing a draft invalidates the client review. An unknown, expired, stale, out-of-window or newly blocked approval cannot open a position. After restart an unconfirmed ticket must be reviewed again; an accepted ticket is an idempotent receipt in the ledger.

- **Choosing an entry:** the chart and console share one order type. To trade immediately, select Market, review the fresh server window and explicitly confirm. For a resting LONG enter at or below the fresh mark; for a resting SHORT enter at or above it. A crossed limit shows the rejected entry and the server mark; preview market instead, preview the suggested limit, or edit manually. Neither shortcut submits or changes the stop or custom target. A moving quote can require another review.
- **Limit:** fills at the approved limit on the first qualifying fresh pilot tick. Expiry (5/15/30/60/90 minutes, default 30) wins over a fill. **Market:** fills atomically on confirmation at the fresh server mark within the displayed ±0.10% window, otherwise review again. Quantity is sized at the adverse end of that window and capped at 1x even at its upper end. Gross/net preview figures use the review mark; the maximum planned loss uses the adverse fill and both fees. The net-ratio target is solved at the adverse fill. No guaranteed fill outside the window, exchange orders, order-book depth or partial-fill simulation.
- **Fixed SL + target:** the target price is frozen at approval (opposite band snapshot, desired net R:R or custom price). First target touch exits at that target; stop touch exits at the observed price, so gaps can lose more than planned. The stop does not move. **BB trailing:** no take-profit order; the target is a reference only. The approved initial stop tightens from fill and the working trail uses live completed opposite bands. No +1% activation change.
- The original plan is stored once in the order's existing `signal` field, including side, method, exit policy, prices, size, equity, fee, risk window, trail distances and expiry. There is no edit endpoint or schema migration. Market fill and protective stop commit together. The same database writer lock serializes confirmations, the strategy, monitor and legacy manual console. The existing single-position rule, cooldown and real-order prohibition remain. Existing rows with no versioned plan keep their previous behavior.
- Chart lines on an active order/position are read-only. F/X marks indicate fills and exits; events after the last completed 4H candle appear at the live edge. Protected profit is positive *estimated net at the working stop*, not a guarantee against gaps. Emergency close is operator-only, position-specific and confirmed.

## V11 planning desk (previous release)

The two V10/Speedy archives were not in the workspace or repository history; this is a compatible implementation from requirements, not a source or pixel-for-pixel restoration. The chart supports zoom, history navigation, linked candle/RSI inspection, manual browser-local levels and draggable scenario prices. Swings use strict two-left/two-right pivots and start only at the *close* of the second confirming bar. Daily analysis requires six contiguous closed 4H candles per UTC day and five contiguous complete days per pivot. Neither level type is a strategy entry filter.

`POST /dashboard/preview` is authenticated, same-origin, read-only, and uses fresh server quotes, completed bands, actual pilot equity and fees. It sizes using the smaller of the fee-aware 4% loss budget and 1x entry notional, rounded down to six quantity decimals. Net reward and risk each include both relevant fill fees. Desired net R:R solves for the exit price after fees; extra move is measured from the opposite BB, zero if the band already suffices. An unreachable positive-price short target is not reported as attainable. Gap losses are not capped. The preview is a snapshot, not a reservation. Dragging a reference target switches to custom price mode.

**Execution boundary:** V11 does not execute custom stops or targets. The separate paper console retains the original fixed initial stop and tighten-only trailing behavior. Working stops can tighten at fill; +1% favorable-move activation is a candidate for separate isolated replay, not an enabled policy. Introducing custom execution requires a persisted immutable plan per order, fill/restart/exit tests and explicit approval; existing positions must not be reinterpreted. The active diary reads recent ledger events for the current order only.

**Unresolved V10 gate:** existing RSI14 thresholds are ≤30 long / ≥70 short over the most recent five closed candles. RSI-SMA14 direction is checked, but no separate RSI-SMA threshold or lookback is specified in this source. Its reading is shown, not silently counted as a new pass/fail gate. No automatic signal predicate changed.

## Stage 3.2/3.3: authenticated paper desk

Open `/dashboard` on the existing **paper pilot** over HTTPS. The pilot root redirects there; `MONITOR_ONLY` retains its status root and cannot execute. Keep the pilot at one worker and one replica. Nothing in the dashboard starts another feed, targets an exchange, or rewrites a historical order. `/api/journal` remains the separate historical read-only journal. The dashboard shows the last 50 closes in the **pilot** ledger, settled equity net of fees, and gross unrealized P&L only when the mark is fresh.

The existing `SOPHIA_JOURNAL_API_TOKEN` signs in a **viewer**. Manual operations require a separate private, randomly generated `SOPHIA_PILOT_OPERATOR_TOKEN` (32+ characters). It must not equal the viewer token. Configure it on the paper pilot only, not in frontend code. If absent, reads still work but writes are locked. Use the native password form; sessions are one-hour Secure, HttpOnly, SameSite=Strict cookies. Key rotation invalidates that role's sessions. Writes require the operator session, a matching Origin and a same-origin action header. No tokens in links, client storage, or logs.

The monitor plots completed 4H candles, BB(20,2), SMA99, Wilder RSI14 and RSI-SMA14. Seven checks decompose the existing strategy: band touch, recent RSI threshold, two RSI turns, two RSI-average turns, setup wick, confirmation direction and breakout. SMA99 is context, not an additional strategy filter. Manual resting limits do not require an automatic signal. Both sources share the same locked book, fee-aware 4% planned risk cap, 1x notional ceiling, immutable initial stop and tighten-only trailing stop. A 30-minute cooldown follows **any position close**, across restarts. Gaps can exceed planned risk. Manual expiry is 5, 15, 30 (default), 60 or 90 minutes. Stale feed or bands lock new actions; emergency close uses the fresh server mark and targets only the named paper position. Retrying a limit request reuses its UUID.

### Operator onboarding and read-only production acceptance

After release approval, use the password generator in the designated operator's password manager to create a unique 48+ character random token. Save it in the operator vault, not in this repository or the preview. In Railway, select **production → sophia-strategy-paper-pilot → Variables**, add `SOPHIA_PILOT_OPERATOR_TOKEN` as a **sealed service variable**, and transfer it privately from the vault. Do not replace the existing journal token, reuse a preview credential, set it as a shared variable, or change the pilot mode, schema, or order flags. Review staged changes before applying; do not apply unrelated changes. Until the new key is configured and deployed, operator access fails closed.

Use the pilot's own HTTPS domain, not the monitor or workspace preview. In a private browser session, sign in at `/dashboard/login` using the vault entry. Confirm `/dashboard/state` reports `role: operator` and `/health` reports `engine_mode: PAPER_PILOT` and `real_orders_enabled: false`. Sign out and confirm the state endpoint returns 401. A fresh viewer session should show the book with a locked console. Do not place a production test order or close a production paper position. Rotate the sealed operator variable and redeploy to invalidate all operator sessions, without rotating the viewer token or changing pilot data.

Run isolated tests: `python -m unittest discover -s tests -t . -v`. To run both backends, set `TEST_PG_URL` **only to a disposable local PostgreSQL database**, never to the pilot connection. The suite uses temporary SQLite files and unique throwaway PostgreSQL schemas. Verify production with read-only requests; do not submit a test trade to the production pilot.
