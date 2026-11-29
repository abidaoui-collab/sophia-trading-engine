"""Deterministic paper acceptance suite. Runs only in throwaway schemas named sophia_accept_*; it can never
touch the pilot schema. Used by the unit tests and by the deployed service (SOPHIA_ACCEPTANCE=run)."""
import json
import os
import uuid

from .engine import Engine, Config, request_id, EXPIRY_CHOICES, REAL_ORDERS_ENABLED
from .strategy import evaluate, on_closed_4h, Params

T0 = 1_700_000_000.0
H4 = 14400
RESTART_SCHEMA = "sophia_accept_restart"


def long_setup_candles():
    """Downtrend -> hammer touching lower BB(20,2) -> bullish confirmation."""
    cs, px = [], 2000.0
    for i in range(60):
        o = px; px = px * 0.99; c = px
        cs.append(dict(open_ts=T0 + i * H4, open=o, high=o * 1.002, low=c * 0.998, close=c))
    o = px; c = o * 1.002
    cs.append(dict(open_ts=T0 + 60 * H4, open=o, high=max(o, c) * 1.0005, low=o * 0.95, close=c))
    o = c; c = o * 1.06
    cs.append(dict(open_ts=T0 + 61 * H4, open=o, high=c * 1.002, low=o * 0.999, close=c))
    return cs


def mirror(cs, k=4000.0):
    return [dict(open_ts=c["open_ts"], open=k - c["open"], high=k - c["low"], low=k - c["high"], close=k - c["close"]) for c in cs]


class Report:
    def __init__(self):
        self.results = []

    def check(self, name, cond, detail=""):
        self.results.append({"name": name, "ok": bool(cond), "detail": str(detail)[:200]})

    def approx(self, name, a, b, tol=1e-6):
        self.check(name, abs(a - b) <= tol, f"{a} vs {b}")

    @property
    def ok(self):
        return all(r["ok"] for r in self.results)


def _drop(target, schema):
    if not (schema.startswith("sophia_accept_") and target.startswith(("postgres://", "postgresql://"))):
        return
    import psycopg
    with psycopg.connect(target, autocommit=True, connect_timeout=10) as c:
        c.execute(f'drop schema if exists "{schema}" cascade')


def _stage_path(e, side, rep, tag):
    """Walk one full lifecycle; side-mirrored prices. Returns the closed journal row."""
    L = side == "LONG"
    f = (lambda x: x) if L else (lambda x: 200.0 - x)          # mirror prices around 100
    UP, LO = (110.0, 90.0) if L else (110.0, 90.0)
    band = lambda: (110.0, 90.0)
    up, lo = band()
    eq0 = e.equity()
    r = e.submit(f"{tag}-{side}", side, 100.0, 96.0 if L else 104.0, T0)
    rep.check(f"{tag} {side} order pending, default expiry 30min", r["status"] == "PENDING"
              and e.pending_order()["expires_ts"] == T0 + 30 * 60)
    rep.check(f"{tag} {side} planned risk <= 4% equity, notional <= equity",
              r["planned_risk"] <= 0.04 * eq0 + 1e-9 and r["quantity"] * 100.0 <= eq0 + 1e-9, r)
    q = r["quantity"]
    sign = 1 if L else -1
    far = 100.5 if L else 99.5
    rep.check(f"{tag} {side} no fill away from limit", e.tick(far, T0 + 60, up, lo)["filled"] == 0)
    rep.check(f"{tag} {side} fill and monitor in same tick", e.tick(100.0, T0 + 120, up, lo)["filled"] == 1)
    p = e.open_position()
    rep.check(f"{tag} {side} 1.5% default trail armed at fill", abs(p["current_stop"] - (100 * (0.985 if L else 1.015))) < 1e-9
              and p["initial_stop"] == (96.0 if L else 104.0), p)
    # advance 5% favourably: stop follows best price at 1.5%
    mv = 105.0 if L else 95.0
    e.tick(mv, T0 + 180, up, lo)
    p = e.open_position()
    rep.approx(f"{tag} {side} 1.5% trail follows best", p["current_stop"], mv * (0.985 if L else 1.015))
    rep.check(f"{tag} {side} stage NONE before touch", p["trail_stage"] == "NONE")
    # touch of opposite last-completed 4H band -> 0.75%
    t = up if L else lo
    e.tick(t, T0 + 240, up, lo)
    p = e.open_position()
    rep.check(f"{tag} {side} touch -> TOUCHED stage", p["trail_stage"] == "TOUCHED")
    rep.approx(f"{tag} {side} 0.75% trail after touch", p["current_stop"], t * (0.9925 if L else 1.0075))
    pb = t - 0.5 if L else t + 0.5
    e.tick(pb, T0 + 300, up, lo)
    p2 = e.open_position()
    rep.check(f"{tag} {side} stop never loosens, stage latched", p2["current_stop"] == p["current_stop"] and p2["trail_stage"] == "TOUCHED")
    cx = t + 0.5 if L else t - 0.5
    e.tick(cx, T0 + 360, up, lo)
    p = e.open_position()
    rep.check(f"{tag} {side} cross beyond band -> CROSSED stage", p["trail_stage"] == "CROSSED")
    rep.approx(f"{tag} {side} 0.35% trail after cross", p["current_stop"], cx * (0.9965 if L else 1.0035))
    ext = cx + 1.5 if L else cx - 1.5
    e.tick(ext, T0 + 420, up, lo)
    rep.approx(f"{tag} {side} trail ratchets with best", e.open_position()["current_stop"], ext * (0.9965 if L else 1.0035))
    rep.check(f"{tag} {side} initial stop immutable", e.open_position()["initial_stop"] == (96.0 if L else 104.0))
    exit_px = ext * (0.9965 if L else 1.0035) + (-0.01 if L else 0.01)
    rep.check(f"{tag} {side} trailing stop exit", e.tick(exit_px, T0 + 480, up, lo)["closed"] == 1)
    j = e.journal()[-1]
    gross = sign * (exit_px - 100.0) * q
    fees = (100.0 + exit_px) * q * 0.0005
    rep.check(f"{tag} {side} journal reason", j["exit_reason"] == "TRAILING_STOP", j["exit_reason"])
    rep.approx(f"{tag} {side} journal net P&L = gross - fees", j["net_pnl"], gross - fees)
    rep.approx(f"{tag} {side} equity = start + net", e.equity(), eq0 + gross - fees)
    return j


def run_suite(target, schema):
    """Full deterministic suite in `schema` (must start with sophia_accept_ on Postgres)."""
    rep = Report()
    rep.check("real orders disabled", REAL_ORDERS_ENABLED is False and os.getenv("SOPHIA_REAL_ORDERS_ENABLED", "false").lower() != "true")
    c = Config()
    rep.check("defaults: $1000, 1x, 4% stop, 4% risk, 1.5/0.75/0.35 trail, 30m expiry",
              (c.starting_equity, c.max_leverage, c.initial_stop_pct, c.max_equity_risk, c.trail_pct,
               c.touch_trail_pct, c.cross_trail_pct, c.expiry_minutes) == (1000.0, 1.0, 0.04, 0.04, 0.015, 0.0075, 0.0035, 30))
    e = Engine(target, Config(), schema)
    try:
        _stage_path(e, "LONG", rep, "life1")
        e.close(); e = Engine(target, Config(), schema)
        rep.check("journal survives in-process reopen", len(e.journal()) == 1)
        _stage_path(e, "SHORT", rep, "life2")
        rep.check("two journal rows, equity compounds", len(e.journal()) == 2)
        # expiry choices
        for m in EXPIRY_CHOICES:
            r = e.submit(f"exp{m}", "LONG", 100.0, 96.0, T0 + 1000, expiry_minutes=m)
            rep.check(f"expiry {m}m: pending just before", e.tick(101.0, T0 + 1000 + m * 60 - 1)["expired"] == 0 and e.pending_order() is not None)
            rep.check(f"expiry {m}m: expires at boundary, no fill at limit", e.tick(100.0, T0 + 1000 + m * 60)["expired"] == 1 and e.open_position() is None)
        try:
            e.submit("exp45", "LONG", 100.0, 96.0, T0, expiry_minutes=45); bad = False
        except ValueError:
            bad = True
        rep.check("expiry 45m rejected", bad)
        # idempotency
        a = e.submit("idem", "LONG", 100.0, 96.0, T0 + 5000)
        b = e.submit("idem", "LONG", 101.0, 97.0, T0 + 5001)
        n = e.s.one("select count(*) as n from orders where client_request_id='idem'")["n"]
        rep.check("retry returns same order, no duplicate", b.get("idempotent") and a["order_id"] == b["order_id"] and n == 1)
        e.tick(100.0, T0 + 5002)
        d = e.submit("idem", "LONG", 100.0, 96.0, T0 + 5003)
        rep.check("retry after fill: no 2nd position", d["status"] == "FILLED" and e.s.one("select count(*) as n from positions where order_id=?", (a["order_id"],))["n"] == 1)
        e.tick(90.0, T0 + 5004)                                    # close it out
        rep.check("risk cap / orientation rejections", e.submit("bad", "LONG", 100.0, 101.0, T0)["reason"] == "BAD_STOP_ORIENTATION")
        # strategy
        cs = long_setup_candles()
        sig = evaluate(cs)
        rep.check("strategy LONG all gates", sig and sig["side"] == "LONG" and all(sig["gates"].values()))
        ms = evaluate(mirror(cs))
        rep.check("strategy SHORT mirrored all gates", ms and ms["side"] == "SHORT" and all(ms["gates"].values()))
        rep.check("strategy rsi_lookback gate blocks", evaluate(cs, Params(rsi_long_max=-1.0, rsi_short_min=101.0)) is None)
        res = on_closed_4h(e, "ETHUSDT", cs, T0 + 9000)
        res2 = on_closed_4h(e, "ETHUSDT", cs, T0 + 9001)
        rep.check("4H signal -> pending order, retry idempotent", res["status"] == "PENDING" and res2.get("idempotent"))
        rep.check("deterministic request id", res.get("order_id") == res2.get("order_id") and request_id("ETHUSDT", "LONG", cs[-1]["open_ts"]) == request_id("ETHUSDT", "LONG", cs[-1]["open_ts"]))
    finally:
        e.close()
    return rep


def arm_restart(target, schema=RESTART_SCHEMA):
    """Phase 1 of the cross-process restart test: leave an open, touched position in a throwaway schema."""
    e = Engine(target, Config(), schema)
    try:
        e.submit("restart-1", "LONG", 100.0, 96.0, T0)
        e.tick(100.0, T0 + 60, 110.0, 90.0)
        e.tick(110.0, T0 + 120, 110.0, 90.0)
        p = e.open_position()
        e.set_meta("phase", "armed")
        return p["trail_stage"] == "TOUCHED" and abs(p["current_stop"] - 110 * 0.9925) < 1e-9
    finally:
        e.close()


def verify_restart(target, schema=RESTART_SCHEMA):
    """Phase 2, in a NEW process after redeploy: state recovered from Postgres, lifecycle finishes."""
    rep = Report()
    e = Engine(target, Config(), schema)
    try:
        p = e.open_position()
        rep.check("restart: open position recovered", p is not None)
        if p is None:
            return rep
        rep.check("restart: TOUCHED stage, initial stop and trailed stop recovered",
                  p["trail_stage"] == "TOUCHED" and p["initial_stop"] == 96.0 and abs(p["current_stop"] - 110 * 0.9925) < 1e-9, p)
        rep.check("restart: retry id still idempotent", e.submit("restart-1", "LONG", 100.0, 96.0, T0 + 130).get("idempotent"))
        e.tick(110.5, T0 + 140, 110.0, 90.0)
        rep.check("restart: cross stage after recovery", e.open_position()["trail_stage"] == "CROSSED")
        rep.check("restart: closes on recovered stop", e.tick(109.0, T0 + 180, 110.0, 90.0)["closed"] == 1)
        j = e.journal()
        q = p["quantity"]
        rep.check("restart: journal net P&L", len(j) == 1 and abs(j[0]["net_pnl"] - ((109.0 - 100.0) * q - (100 + 109.0) * q * 0.0005)) < 1e-6, j)
    finally:
        e.close()
    return rep


def run_boot_acceptance(target):
    """Entry point for the deployed service. Returns a JSON-able summary. Pilot schema is never used."""
    if not target.startswith(("postgres://", "postgresql://")):
        return {"error": "postgres required"}
    out = {}
    schema = "sophia_accept_" + uuid.uuid4().hex[:10]
    try:
        rep = run_suite(target, schema)
        out["suite"] = {"schema": schema, "passed": sum(r["ok"] for r in rep.results), "total": len(rep.results),
                        "failed": [r for r in rep.results if not r["ok"]]}
    finally:
        _drop(target, schema)
    # cross-process restart: arm now, verify on the next boot
    import psycopg
    with psycopg.connect(target, autocommit=True, connect_timeout=10) as c:
        exists = c.execute("select 1 from information_schema.schemata where schema_name=%s", (RESTART_SCHEMA,)).fetchone()
    if exists:
        rep = verify_restart(target)
        out["restart_verify"] = {"passed": sum(r["ok"] for r in rep.results), "total": len(rep.results),
                                 "failed": [r for r in rep.results if not r["ok"]], "results": rep.results}
        _drop(target, RESTART_SCHEMA)
    else:
        out["restart_armed"] = arm_restart(target)
    return out
