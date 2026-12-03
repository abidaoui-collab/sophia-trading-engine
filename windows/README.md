# Sophia V12.2 — standalone Windows paper desk

**A separate simulation on this PC.** No exchange login, Binance key, Railway CLI, cloud database, subscription or tunnel. This package is based on the V12.2 futures branch; it is not a production release or a migration. Only use the official public feed where you and this application are authorized to do so. Browser REST success is not a WebSocket or licensing check. If the intended connection is restricted, stop; don't try a VPN, proxy, relay or alternate endpoint.

## Start from the downloaded source ZIP

1. Use Docker Desktop with **Linux containers** and a local Windows Docker context (named pipe), Compose v2 with `--wait`, and an accurate system clock. Ensure Docker Desktop is already available under a suitable license; no purchase is required or authorized by these instructions. Keep port 8080 free. Extract the entire ZIP into a normal local folder. Open PowerShell **in the extracted folder containing `windows` and `app`**. Review `windows/Preflight.ps1` before running it. If Windows marks the downloaded script as blocked, use your organization's normal script-review/unblock process; do not disable execution policy globally.
2. Run the network test only:

   ```powershell
   .\windows\Preflight.ps1
   ```

   It builds a local image, then starts a **disposable preflight container with no ledger volume, ports, dashboard, account or order code running**. Expect `status: PASS`, `closed_bars: 500`, a trade price, two independently sampled marks, and nonnegative ages ≤15 seconds for all three channels. Failure exits nonzero, with no new desk started. Docker build needs network for the Python base image/dependencies. A running desk is not stopped or changed by the preflight-only command.
3. Only if you want an independent, automatically evaluating **paper** book, start it explicitly:

   ```powershell
   .\windows\Preflight.ps1 -StartPaperDesk
   Invoke-RestMethod http://localhost:8080/health
   ```

   The startup command repeats the preflight. Wait for `market_ready: True`, `instrument: BINANCE:ETHUSDT.P`, `state: RUNNING` and `real_orders_enabled: False`. A healthy HTTP server alone is not market readiness. If startup fails, `docker compose -f windows/compose.yaml ps` and `docker compose -f windows/compose.yaml logs --tail 30 desk` show local status. Do not send tokens or your ledger to anyone.
4. Open **http://localhost:8080/dashboard** in current Edge or Chrome. Use **viewer** first. The container generates distinct local login tokens, stored privately inside the ledger volume, never in the image, Git or a Compose environment file. On a trusted PC with clipboard history/cloud sync disabled, copy the viewer login without printing it:

   ```powershell
   docker compose -f windows/compose.yaml exec -T desk cat /data/viewer.key | Set-Clipboard
   ```

   Paste into the login form, then clear with `Set-Clipboard -Value ' '`. For manual **paper** execution use `/data/operator.key` instead. Neither token is an exchange credential. Use the literal `localhost` URL for the secure host-only session cookie; don't weaken browser cookie security. Do not publish a LAN port, forward it, or share a Docker context. Anyone with local Docker admin access effectively controls the ledger.

## What the preflight and desk use

* `https://fapi.binance.com/fapi/v1/klines?symbol=ETHUSDT&interval=4h&limit=501`: 500 contiguous, completed, UTC-aligned 4H bars. `https://fapi.binance.com/fapi/v1/premiumIndex?symbol=ETHUSDT`: check symbol, timestamp and positive mark. No REST redirects, alternate sources, or credentials.
* `wss://fstream.binance.com/market/stream?streams=ethusdt@aggTrade/ethusdt@markPrice@1s/ethusdt@kline_4h`: current USD-M **market** route. The preflight waits up to 25 seconds for synchronized events after REST, checks symbol and event ages, trade time, forming interval and OHLC, and prints each lane's age. REST and WS marks need not be identical when sampled at different times. See [Binance's USD-M market stream documentation](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/ws-streams/market). HTTP 451, DNS/TLS failures, silence, bad history, stale marks and clock skew are failures, not permission to use a fallback.
* Contract trades execute simulated fills/stops; the exchange mark is separate for exposure and estimated liquidation. The forming candle and its readiness are provisional. Automatic signals, S&R and trailing BB reference use confirmed bars only. Original authentication, planned-risk limit, cooldown, fees and book guards remain. No funding is booked; liquidation is an estimate. No real orders or account client exist.

## Persistence and PC acceptance

`docker compose -f windows/compose.yaml stop desk` stops the writer. `docker compose -f windows/compose.yaml start desk` resumes **the same** local book. `restart: unless-stopped` handles Docker restarts unless you stopped it. No monitoring occurs while Windows sleeps, Docker is closed, or the feed is unavailable; fills, stops and liquidations are not exchange guarantees. Recovery does not reconstruct missed intrabar moves. Use the same project name (`sophia-local-v122`); no scaling, alternate project names or copies trading the same account. A volume lock rejects a second local writer to the same ledger. Do not delete volumes or use `down -v`.

Before relying on this PC: run preflight; sign in as viewer; verify instrument, distinct trade/mark, advancing countdown, provisional indicators and confirmed readings. Across a real 00/04/08/12/16/20 UTC boundary, check that the old forming bar becomes exactly one confirmed Binance contract bar and the next starts. A trade-ready state must drop on lost feeds and only recover after reconciliation. With a flat disposable book, stop/restart and verify journal/equity are unchanged and no signal is duplicated. **These are PC acceptance steps, not claims of live Riyadh validation.**

## Backups and explicit history import design

The local SQLite ledger is `/data/local-paper.sqlite3` on the `ledger` named volume; positions, orders, events, paper plans, P&L observations, cooldown and signal watermarks travel together. For a local backup, stop the desk cleanly, then use Docker Desktop's **Volumes → Export** for the whole stopped ledger volume (including any WAL files). Protect the backup: it also contains local authentication files. Keep the original volume; checksum the export (`Get-FileHash -Algorithm SHA256`) and record UTC time, source installation, instrument and code commit. Restore **offline** to a fresh empty test volume, never over the only copy; verify SQLite `PRAGMA integrity_check`, order/position counts, open/pending IDs, equity and watermarks before accepting. Resume a restored operational ledger only after the original writer is retired; two copies of an operational ledger have independent locks. A backup is not a cross-instrument conversion.

**Cloud/foreign history import is design only.** No automatic import/export from Railway, discovery of accounts or database connections. An explicitly authorized export should be versioned, checksummed and scoped to final historical records, original venue/instrument, UTC timestamps, immutable plan/fee fields and source IDs. Leave open/pending plans at their owner. Validate in a staging archive, deduplicate by `(source installation, entity type, original ID)`, reject conflicting records, reconcile counts/P&L and get human sign-off. Keep imported history read-only, separate from executable positions, local equity, idempotency keys and signal watermarks. Never import credentials, working orders, unlabelled spot prices as futures or inferred funding costs. No cross-book import tool is provided.

**Optional cloud dashboard design only:** after entitlement and security review, consider a separate opt-in, authenticated outbound publisher of delayed derived account totals/closed paper-trade summaries with source IDs, sequence numbers and idempotent ingestion. Minimize fields, audit access, review retention and revocation; totals may themselves be licensed. No ticks, marks, candles, indicator series, feed forwarding, inbound tunnel, remote order/control path, or cloud execution. No publisher or receiver is implemented. Railway remains separate and unchanged.
