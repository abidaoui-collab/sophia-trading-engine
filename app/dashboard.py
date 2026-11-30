"""Same-origin paper console. The journal credential can view but can never trade."""

import hashlib
import hmac
import math
import os
import secrets
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from .pilot import BAND_GRACE, FOUR_H
from .planner import Draft, preview, swings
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


def dashboard_router(get_pilot):
    router = APIRouter()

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
            e, now, candles = p.engine, p.clock(), p.candles or []
            if not e:
                raise HTTPException(503, "Paper pilot unavailable")
            pos, pending, equity = e.open_position(), e.pending_order(), e.equity()
            mark = quote(p, now)
            unrealized = (
                (mark - pos["entry_price"])
                * pos["quantity"]
                * (1 if pos["side"] == "LONG" else -1)
                if pos and mark
                else None
                if pos
                else 0
            )
            gates = evaluate(candles, detail=True)
            journal = e.s.all(
                "select id,side,quantity,entry_price,exit_price,exit_reason,net_pnl,closed_ts from positions where status='CLOSED' order by closed_ts desc,id desc limit 50"
            )
            return JSONResponse(
                {
                    "role": role,
                    "state": p.state["state"],
                    "mark": mark,
                    "last_tick": p.state["last_tick_at"],
                    "last_price": p.state["last_price"],
                    "as_of": now,
                    "fresh": mark is not None,
                    "series": chart(candles),
                    "swings": swings(candles, now),
                    "fee_rate": e.cfg.fee_rate,
                    "diary": e.s.all(
                        "select ts,kind,details from events where order_id=? order by id desc limit 16",
                        (pos["order_id"] if pos else pending["id"],),
                    )
                    if pos or pending
                    else [],
                    "gates": gates["checks"] if gates else {},
                    "equity": equity,
                    "realized": equity - e.cfg.starting_equity,
                    "unrealized": unrealized,
                    "position": pos,
                    "pending": pending,
                    "cooldown_until": e.cooldown_until(),
                    "journal": journal,
                },
                headers=HEADERS,
            )

    @router.post("/dashboard/preview")
    def plan(body: Draft, request: Request):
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
                result = preview(
                    body, e.cfg, e.equity(), upper if body.side == "LONG" else lower
                )
            except ValueError as exc:
                raise HTTPException(422, str(exc))
            blockers = []
            if role != "operator":
                blockers.append("Viewer access")
            if (body.side == "LONG" and body.entry > mark) or (
                body.side == "SHORT" and body.entry < mark
            ):
                blockers.append("Entry is not a resting limit")
            if e.open_position() or e.pending_order():
                blockers.append("Book occupied")
            if e.cooldown_until() > now:
                blockers.append("Cooldown active")
            return JSONResponse(
                dict(
                    result, as_of=now, mark=mark, blockers=blockers, preview_only=True
                ),
                headers=HEADERS,
            )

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
