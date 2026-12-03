"""Same-origin paper console. The journal credential can view but can never trade."""

import csv
import io
import hashlib
import hmac
import math
import os
import secrets
import time
from collections import OrderedDict
from contextlib import nullcontext
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from datetime import datetime, timezone, timedelta
from fastapi.responses import (
    StreamingResponse,
    FileResponse,
    JSONResponse,
    RedirectResponse,
)
from pydantic import BaseModel, ConfigDict, Field

from .futures import PERP, SPOT
from .pilot import BAND_GRACE, FOUR_H
from .planner import swings
from . import observations
from .trade import TradeDraft, terms, liquidation
from .strategy import bands_at, evaluate, rsi_series, sma_series

ASSETS = Path(__file__).with_name("ui")
COOKIE = "__Host-sophia"
KEYS = {"viewer": "SOPHIA_JOURNAL_API_TOKEN", "operator": "SOPHIA_PILOT_OPERATOR_TOKEN"}
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
}


def key(role):
    value = os.getenv(KEYS.get(role, ""), "").encode()
    if role == "operator" and hmac.compare_digest(
        value, os.getenv(KEYS["viewer"], "").encode()
    ):
        return b""  # do not accidentally upgrade a read-only token
    return value if len(value) >= 32 else b""


def signature(secret, payload):
    return hmac.new(
        secret, ("dashboard-session/" + payload).encode(), hashlib.sha256
    ).hexdigest()


def role_for(request):
    parts = request.cookies.get(COOKIE, "").split(".")
    if len(parts) == 4:
        role, expires, _, sig = parts
        secret = key(role)
        if (
            secret
            and expires.isascii()
            and expires.isdigit()
            and len(expires) <= 11
            and int(expires) > time.time()
            and hmac.compare_digest(
                signature(secret, ".".join(parts[:3])).encode(), sig.encode()
            )
        ):
            return role
    return None


def same_origin(request):
    origin = urlsplit(request.headers.get("origin", ""))
    if origin.netloc != request.headers.get("host") or not (
        origin.scheme == "https"
        or (
            origin.scheme == "http"
            and origin.hostname in ("localhost", "127.0.0.1", "::1")
        )
    ):
        raise HTTPException(403, "Same-origin request required")


def access(request, write=False):
    role = role_for(request)
    if not role:
        raise HTTPException(401, "Sign in required")
    if write:
        same_origin(request)
        if role != "operator" or request.headers.get("x-sophia-action") != "paper":
            raise HTTPException(403, "Paper operator access required")
    return role


def quote(p, now):
    tick = p.state.get("last_tick_at")
    if (
        p.state["state"] != "RUNNING"
        or not tick
        or not 0 <= now - tick <= max(2 * p.interval, 15)
    ):
        return None
    if not p.candles or now > p.candles[-1]["open_ts"] + 2 * FOUR_H + BAND_GRACE:
        return None
    px = p.state["last_price"]
    if p.feed:
        feed = p.feed.snapshot()
        if p.state.get('instrument') == PERP and not p.synchronized(now):
            return None
        if feed["stale"] or not feed["connected"]:
            return None
        px = feed["last_price"]
    return px if px and math.isfinite(px) and px > 0 else None


def chart(candles):
    closes = [c["close"] for c in candles]
    rs = rsi_series(closes)
    avg, slow = sma_series(rs, 14), sma_series(closes, 99)
    series = []
    for i, c in enumerate(candles):
        high, mid, low = bands_at(closes, i) if i >= 19 else (None, None, None)
        series.append(
            dict(
                c, upper=high, middle=mid, lower=low, sma=slow[i], rsi=rs[i], avg=avg[i]
            )
        )
    return series


class Limit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    side: Literal["LONG", "SHORT"]
    limit_price: float = Field(gt=0.000001, le=1e9, allow_inf_nan=False)
    expiry_minutes: Literal[5, 15, 30, 60, 90] = 30


class Approval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticket: UUID
    confirmed: Literal[True]


def dashboard_router(get_pilot):
    router = APIRouter()
    # Unconfirmed previews are intentionally transient. Accepted receipts survive restarts.
    tickets = OrderedDict()

    def receipt(request, ticket):
        identity = request.cookies[COOKIE] + ":" + str(ticket)
        return "desk:" + hashlib.sha256(identity.encode()).hexdigest()

    def pilot():
        p = get_pilot()
        if not p or not p.engine:
            raise HTTPException(503, "Paper pilot unavailable")
        return p

    @router.get("/dashboard/login")
    def login_page():
        return FileResponse(ASSETS / "login.html", headers=HEADERS)

    @router.post("/dashboard/login")
    async def login(request: Request):
        same_origin(request)
        if request.headers.get("content-type") != "application/x-www-form-urlencoded":
            raise HTTPException(415)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 2048:
                raise HTTPException(413)
        token = parse_qs(raw.decode(errors="replace")).get("token", [""])[0].encode()
        for role in KEYS:
            secret = key(role)
            if secret and hmac.compare_digest(secret, token):
                payload = f"{role}.{int(time.time()) + 3600}.{secrets.token_hex(16)}"
                response = RedirectResponse("/dashboard", 303, headers=HEADERS)
                response.set_cookie(
                    COOKIE,
                    payload + "." + signature(secret, payload),
                    max_age=3600,
                    secure=True,
                    httponly=True,
                    samesite="strict",
                    path="/",
                )
                return response
        return FileResponse(
            ASSETS / "login-error.html", status_code=401, headers=HEADERS
        )

    @router.post("/dashboard/logout")
    def logout(request: Request):
        same_origin(request)
        response = RedirectResponse("/dashboard/login", 303, headers=HEADERS)
        response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="strict")
        return response

    @router.get("/dashboard")
    def page(request: Request):
        if not role_for(request):
            return RedirectResponse("/dashboard/login", 303, headers=HEADERS)
        return FileResponse(ASSETS / "dashboard.html", headers=HEADERS)

    @router.get("/dashboard/assets/{name}")
    def asset(name: Literal["style.css", "console.js", "planner.js", "planner.css"]):
        return FileResponse(ASSETS / name, headers=HEADERS)

    @router.get("/dashboard/state")
    def state(request: Request):
        role = access(request)
        p = pilot()
        with p.lock:
            e, candles = p.engine, p.candles or []
            if not e:
                raise HTTPException(503, "Paper pilot unavailable")
            pos, pending, equity = e.open_position(), e.pending_order(), e.equity()
            journal = e.s.all(
                "select p.id,p.order_id,p.side,p.quantity,p.entry_price,p.exit_price,p.exit_reason,p.net_pnl,p.opened_ts,p.closed_ts,o.signal as order_signal from positions p join orders o on o.id=p.order_id where p.status='CLOSED' order by p.closed_ts desc,p.id desc limit 50"
            )
            diary = e.s.all(
                "select ts,kind,details,order_id from events order by id desc limit 40"
            )
            # Date the snapshot and test freshness after potentially slow database reads.
            now = p.clock()
            with p.feed.lock if p.feed else nullcontext():
                mark = quote(p, now)
                instrument = p.state.get('instrument') or SPOT
                live = p.feed.snapshot() if p.feed and instrument == PERP and mark is not None else {}
            valuation = live.get('exchange_mark') if instrument == PERP else mark
            unrealized = (
                (valuation - pos["entry_price"])
                * pos["quantity"]
                * (1 if pos["side"] == "LONG" else -1)
                if pos and valuation
                else None
                if pos
                else 0
            )
            forming = live.get('forming')
            series = chart(candles + ([forming] if forming else []))
            provisional = dict(series.pop(), forming=True) if forming else None
            trial = evaluate(candles+[forming], detail=True) if forming else None
            for trade in (pos, pending):
                if trade:
                    trade['instrument'] = e.trade_instrument(trade)
            gates = evaluate(candles, detail=True)
            for row in journal:
                row["approved_plan"] = e.position_plan(row)
                row['instrument'] = e.trade_instrument(row)
                row.pop("order_signal")
            return JSONResponse(
                {
                    "role": role,
                    "state": p.state["state"],
                    "mark": mark,
                    "last_tick": p.state["last_tick_at"],
                    "last_price": p.state["last_price"],
                    "as_of": now,
                    "fresh": mark is not None,
                    'instrument': instrument, 'migration': p.state.get('migration'),
                    'valid_until': live.get('valid_until'),
                    'last_trade': mark, 'exchange_mark': live.get('exchange_mark'), 'forming': provisional,
                    'provisional_gates': trial['checks'] if trial else {},
                    'series': series,
                    "swings": swings(candles, now),
                    "fee_rate": e.cfg.fee_rate,
                    "net_live": e.net_at(pos, mark) if pos and mark else None,
                    "liquidation": liquidation(
                        pos["entry_price"],
                        pos["side"],
                        a["leverage"],
                        a["fee"],
                        a["maintenance"],
                    )
                    if pos and (a := e.position_plan(pos)) and a.get("version") == 2
                    else None,
                    "diary": diary,
                    "gates": gates["checks"] if gates else {},
                    "equity": equity,
                    "realized": equity - e.cfg.starting_equity,
                    "unrealized": unrealized,
                    "active_plan": e.position_plan(pos)
                    if pos
                    else e.position_plan({"order_signal": pending["signal"]})
                    if pending
                    else None,
                    "stop_net": (
                        pos["quantity"]
                        * (
                            (pos["current_stop"] - pos["entry_price"])
                            * (1 if pos["side"] == "LONG" else -1)
                            - (pos["entry_price"] + pos["current_stop"])
                            * (e.position_plan(pos) or {}).get("fee", e.cfg.fee_rate)
                        )
                    )
                    if pos
                    else None,
                    "position": pos,
                    "pending": pending,
                    "cooldown_until": journal[0]["closed_ts"] + e.cfg.cooldown_seconds
                    if journal and e.cfg.cooldown_seconds
                    else 0,
                    "journal": journal,
                },
                headers=HEADERS,
            )

    def journal_position(e, pid):
        pos = e.s.one("select id,order_id,net_pnl from positions where id=?", (pid,))
        if not pos:
            raise HTTPException(404, "Paper position not found")
        return pos

    def points(e, pid, after, end):
        return e.s.all(
            "select id,ts,price,net,equity_pct from pnl_path where position_id=? and id>? and id<=? order by id limit 500",
            (pid, after, end),
        )

    @router.get("/dashboard/journal/{pid}/path")
    def path(pid: int, request: Request, after: int = 0):
        access(request)
        p = pilot()
        with p.lock:
            e = p.engine
            pos = journal_position(e, pid)
            batch = points(e, pid, after, 2**63 - 1)
            # Only persisted monitor marks; never infer a path from historical fills.
            diary = e.s.all(
                "select ts,kind,details from events where order_id=? order by id desc limit 100",
                (pos["order_id"],),
            )
            return JSONResponse(
                dict(
                    diary=diary,
                    **observations.stats(e.s, pos),
                    points=batch,
                    next_cursor=batch[-1]["id"] if len(batch) == 500 else None,
                ),
                headers=HEADERS,
            )

    @router.get("/dashboard/journal/{pid}/path.csv")
    def export(pid: int, request: Request):
        access(request)
        p = pilot()
        with p.lock:
            pos = journal_position(p.engine, pid)
            end = (
                p.engine.s.one(
                    "select max(id) as id from pnl_path where position_id=?", (pid,)
                )["id"]
                or 0
            )
            gap = observations.stats(p.engine.s, pos)["gap"]

        def rows():
            yield "position_id,monitor_time_riyadh,price_usdt,estimated_net_usd,equity_pct,known_gap\r\n"
            cursor = 0
            while cursor < end:
                with p.lock:
                    batch = points(p.engine, pid, cursor, end)
                if not batch:
                    break
                buf = io.StringIO()
                writer = csv.writer(buf)
                for r in batch:
                    stamp = datetime.fromtimestamp(
                        r["ts"], timezone(timedelta(hours=3))
                    ).isoformat()
                    writer.writerow(
                        (pid, stamp, r["price"], r["net"], r["equity_pct"], int(gap))
                    )
                yield buf.getvalue()
                cursor = batch[-1]["id"]

        return StreamingResponse(
            rows(),
            media_type="text/csv",
            headers={
                **HEADERS,
                "Content-Disposition": f'attachment; filename="sophia-{pid}-observed.csv"',
            },
        )

    @router.post("/dashboard/orders/{oid}/cancel")
    def cancel(oid: int, request: Request):
        access(request, True)
        p = pilot()
        with p.lock:
            try:
                return p.engine.cancel(oid, p.clock())
            except ValueError as exc:
                raise HTTPException(409, str(exc))

    @router.post("/dashboard/preview")
    def plan(body: TradeDraft, request: Request):
        role = access(request)
        same_origin(request)
        p = pilot()
        with p.lock:
            e, now = p.engine, p.clock()
            mark = quote(p, now)
            if not e or mark is None or len(p.candles or []) < 20:
                raise HTTPException(
                    409, "A fresh mark and 20 closed candles are required."
                )
            closed = [c for c in p.candles if c["open_ts"] + FOUR_H <= now]
            if len(closed) < 20:
                raise HTTPException(409, "Insufficient closed candle history.")
            upper, _, lower = bands_at([c["close"] for c in closed], len(closed) - 1)
            try:
                result, approved = terms(
                    body,
                    e.cfg,
                    e.equity(),
                    mark,
                    upper if body.side == "LONG" else lower,
                    now,
                )
                approved['instrument'] = e.instrument
                if e.instrument == PERP:
                    approved['feed_generation'] = p.feed.generation
                approved["candle"] = closed[-1]["open_ts"]
            except ValueError as exc:
                raise HTTPException(422, str(exc))
            blockers = []
            if e.instrument == PERP:
                live_mark = p.feed.snapshot()['exchange_mark']
                if not live_mark or (live_mark-approved['liquidation'])*(1 if body.side=='LONG' else -1) <= approved['high']*approved['stop_buffer']:
                    blockers.append('Exchange mark too close to estimated liquidation')
            if not e.entries_enabled:
                blockers.append('Instrument migration pending')
            if role != "operator":
                blockers.append("Viewer access")
            non_resting = body.order_type == "LIMIT" and (
                (body.side == "LONG" and body.entry > mark)
                or (body.side == "SHORT" and body.entry < mark)
            )
            if non_resting:
                bound = "below" if body.side == "LONG" else "above"
                blockers.append(
                    f"{body.side} limit {body.entry} must be at or {bound} "
                    f"the server {'last trade' if e.instrument == PERP else 'mark'} of {mark} USDT."
                )
            if e.open_position() or e.pending_order():
                blockers.append("Book occupied")
            if e.cooldown_until() > now:
                blockers.append("Cooldown active")
            ticket = None
            if not blockers:
                ticket = str(uuid4())
                tickets[receipt(request, ticket)] = approved
                if len(tickets) > 256:
                    tickets.popitem(last=False)
            return JSONResponse(
                dict(
                    result,
                    as_of=now,
                    mark=mark,
                    blockers=blockers,
                    non_resting=non_resting,
                    preview_only=True,
                    ticket=ticket,
                    plan=approved,
                ),
                headers=HEADERS,
            )

    @router.post("/dashboard/confirm")
    def confirm(body: Approval, request: Request):
        access(request, True)
        cid = receipt(request, body.ticket)
        p = pilot()
        with p.lock, p.feed.lock if p.feed else nullcontext():
            if not p.engine:
                raise HTTPException(503, "Paper pilot unavailable")

            def validate():
                plan = tickets.get(cid)
                if not plan:
                    raise ValueError("Unknown preview; review again.")
                now = p.clock()
                mark = quote(p, now)
                if (
                    mark is None
                    or not p.candles
                    or p.candles[-1]["open_ts"] != plan["candle"]
                ):
                    raise ValueError(
                        "Quote or band reference changed or stale; review again."
                    )
                if plan['instrument'] == PERP:
                    if p.state.get('instrument') != PERP or plan['feed_generation'] != p.feed.generation:
                        raise ValueError('Futures stream reconnected; review again.')
                    return plan, mark, now, p.feed.snapshot()['exchange_mark']
                return plan, mark, now

            try:
                r = p.engine.approve(cid, validate)
            except ValueError as exc:
                raise HTTPException(409, str(exc))
            if p.feed and not r["idempotent"]:
                p.feed.reset_path()
            tickets.pop(cid, None)
            return JSONResponse(r, headers=HEADERS)

    @router.post("/dashboard/limit")
    def submit(body: Limit, request: Request):
        access(request, True)
        p = pilot()
        with p.lock, p.feed.lock if p.feed else nullcontext():
            e, now = p.engine, p.clock()
            if not e:
                raise HTTPException(503, "Paper pilot unavailable")
            cid = "manual:" + str(body.request_id)
            old = e.s.one("select * from orders where client_request_id=?", (cid,))
            if old:
                if (
                    old["side"] != body.side
                    or old["limit_price"] != body.limit_price
                    or (
                        old["status"] != "REJECTED"
                        and old["expires_ts"] - old["created_ts"]
                        != body.expiry_minutes * 60
                    )
                ):
                    raise HTTPException(409, "Request ID already used with other terms")
                return {
                    "order_id": old["id"],
                    "status": old["status"],
                    "idempotent": True,
                    "reason": old["rejection_reason"],
                }
            mark = quote(p, now)
            if mark is None:
                raise HTTPException(409, "Fresh market data required")
            if not e.entries_enabled:
                raise HTTPException(409, 'Instrument migration pending')
            price = body.limit_price
            if (body.side == "LONG" and price > mark) or (
                body.side == "SHORT" and price < mark
            ):
                raise HTTPException(
                    409, "Limit must be on the resting side of the current mark"
                )
            stop = price * (
                1 + (-1 if body.side == "LONG" else 1) * e.cfg.initial_stop_pct
            )
            result = e.submit(
                cid,
                body.side,
                price,
                stop,
                now,
                body.expiry_minutes,
                signal={"source": "manual"},
            )
            if (
                p.feed
                and result["status"] == "PENDING"
                and not result.get("idempotent")
            ):
                # No position or other order exists. Pre-submission extrema cannot fill this limit.
                p.feed.reset_path()
            return result

    @router.post("/dashboard/positions/{position_id}/close")
    def close(position_id: int, request: Request):
        access(request, True)
        p = pilot()
        with p.lock:
            now = p.clock()
            px = quote(p, now)
            if px is None or not p.engine:
                raise HTTPException(409, "Fresh market data required")
            try:
                return p.engine.emergency_close(position_id, px, now)
            except LookupError:
                raise HTTPException(404, "Position not found")

    return router
