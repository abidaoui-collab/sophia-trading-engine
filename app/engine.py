"""Sophia paper engine core. Paper only: no exchange client, no credentials, no real orders.

State lives in SQLite (WAL) so a new Engine on the same file recovers pending orders and
open positions after a restart. All time and price inputs are explicit, so runs are deterministic.
"""
import hashlib
import json
import math
import sqlite3
from dataclasses import dataclass

REAL_ORDERS_ENABLED = False  # hard-coded; there is no code path that places a real order


@dataclass(frozen=True)
class Config:
    starting_equity: float = 10000.0
    max_equity_risk: float = 0.04      # risk cap per trade, incl. round-trip fees
    max_leverage: float = 3.0
    fee_rate: float = 0.0005           # per side, on notional
    trail_pct: float = 0.015           # trailing stop distance from best price
    touch_pct: float = 0.0075          # "touch" tolerance around a Bollinger band
    cross_pct: float = 0.0035          # close beyond the band by more than this invalidates
    initial_stop_pct: float = 0.015
    expiry_minutes: int = 240          # pending limit lifetime (one 4H bar)


SCHEMA = """
create table if not exists orders(
  id integer primary key autoincrement, client_request_id text unique not null,
  side text not null, limit_price real not null, quantity real not null,
  initial_stop real not null, target_band real, status text not null,
  planned_risk real not null, equity_at_request real not null,
  created_ts real not null, expires_ts real not null, rejection_reason text);
create table if not exists positions(
  id integer primary key autoincrement, order_id integer unique not null,
  side text not null, entry_price real not null, quantity real not null,
  initial_stop real not null, current_stop real not null, best_price real not null,
  status text not null, opened_ts real not null, closed_ts real, exit_price real,
  exit_reason text, gross_pnl real, fees real, net_pnl real);
create table if not exists events(
  id integer primary key autoincrement, ts real, kind text, order_id integer,
  position_id integer, details text);
"""


def request_id(symbol, side, candle_open_ts):
    """Deterministic identity: a retry of the same 4H signal maps to the same id."""
    return hashlib.sha256(f"{symbol}|{side}|{int(candle_open_ts)}".encode()).hexdigest()[:32]


class Engine:
    def __init__(self, path, cfg=Config()):
        self.cfg = cfg
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("pragma journal_mode=wal")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    # -- helpers
    def _event(self, ts, kind, order_id=None, position_id=None, **d):
        self.db.execute("insert into events(ts,kind,order_id,position_id,details) values(?,?,?,?,?)",
                        (ts, kind, order_id, position_id, json.dumps(d, sort_keys=True)))

    def equity(self):
        n = self.db.execute("select coalesce(sum(net_pnl),0) from positions where status='CLOSED'").fetchone()[0]
        return self.cfg.starting_equity + n

    def events(self, kind=None):
        q = "select * from events" + (" where kind=?" if kind else "") + " order by id"
        return [dict(r) for r in self.db.execute(q, (kind,) if kind else ())]

    def open_position(self):
        return self.db.execute("select * from positions where status='OPEN'").fetchone()

    def pending_order(self):
        return self.db.execute("select * from orders where status='PENDING'").fetchone()

    # -- order intake
    def submit(self, client_request_id, side, limit_price, stop, now, target_band=None, expiry_minutes=None):
        """Idempotent: an existing client_request_id returns the stored order unchanged."""
        c = self.cfg
        if side not in ("LONG", "SHORT"):
            raise ValueError("side")
        self.db.execute("begin immediate")
        try:
            row = self.db.execute("select * from orders where client_request_id=?", (client_request_id,)).fetchone()
            if row:
                self.db.execute("commit")
                return {"order_id": row["id"], "status": row["status"], "idempotent": True}
            eq = self.equity()
            ok = (stop < limit_price) if side == "LONG" else (stop > limit_price)
            if not ok or limit_price <= 0 or stop <= 0:
                return self._reject(client_request_id, side, limit_price, stop, 0, eq, now, "BAD_STOP_ORIENTATION")
            dist = abs(limit_price - stop)
            fee_per_unit = (limit_price + stop) * c.fee_rate     # round trip at entry and stop
            qty = math.floor(min(eq * c.max_equity_risk / (dist + fee_per_unit),
                                 eq * c.max_leverage / limit_price) * 1e6) / 1e6
            risk = dist * qty + fee_per_unit * qty
            if qty <= 0 or risk > eq * c.max_equity_risk + 1e-9:
                return self._reject(client_request_id, side, limit_price, stop, qty, eq, now, "RISK_CAP")
            if self.open_position() or self.pending_order():
                return self._reject(client_request_id, side, limit_price, stop, qty, eq, now, "POSITION_OR_PENDING_EXISTS")
            exp = now + 60 * (expiry_minutes or c.expiry_minutes)
            cur = self.db.execute(
                "insert into orders(client_request_id,side,limit_price,quantity,initial_stop,target_band,status,"
                "planned_risk,equity_at_request,created_ts,expires_ts) values(?,?,?,?,?,?,'PENDING',?,?,?,?)",
                (client_request_id, side, limit_price, qty, stop, target_band, risk, eq, now, exp))
            self._event(now, "ORDER_PENDING", cur.lastrowid, qty=qty, risk=risk)
            self.db.execute("commit")
            return {"order_id": cur.lastrowid, "status": "PENDING", "quantity": qty, "planned_risk": risk}
        except Exception:
            self.db.execute("rollback")
            raise

    def _reject(self, cid, side, lp, stop, qty, eq, now, reason):
        cur = self.db.execute(
            "insert into orders(client_request_id,side,limit_price,quantity,initial_stop,status,planned_risk,"
            "equity_at_request,created_ts,expires_ts,rejection_reason) values(?,?,?,?,?,'REJECTED',0,?,?,?,?)",
            (cid, side, lp, qty, stop, eq, now, now, reason))
        self._event(now, "ORDER_REJECTED", cur.lastrowid, reason=reason)
        self.db.execute("commit")
        return {"order_id": cur.lastrowid, "status": "REJECTED", "reason": reason}

    # -- monitoring: one tick = expiry, fill, then the position monitor on the SAME price
    def tick(self, price, now, upper_band=None, lower_band=None):
        out = {"expired": 0, "filled": 0, "closed": 0, "stop_moved": 0}
        self.db.execute("begin immediate")
        try:
            o = self.pending_order()
            if o:
                if now >= o["expires_ts"]:
                    self.db.execute("update orders set status='EXPIRED' where id=?", (o["id"],))
                    self._event(now, "ORDER_EXPIRED", o["id"]); out["expired"] += 1
                elif (price <= o["limit_price"]) if o["side"] == "LONG" else (price >= o["limit_price"]):
                    fill = o["limit_price"]  # limit fills at limit, never at a better-than-limit price
                    # initial stop is already on the position at fill time: no unprotected window
                    cur = self.db.execute(
                        "insert into positions(order_id,side,entry_price,quantity,initial_stop,current_stop,"
                        "best_price,status,opened_ts) values(?,?,?,?,?,?,?,'OPEN',?)",
                        (o["id"], o["side"], fill, o["quantity"], o["initial_stop"], o["initial_stop"], fill, now))
                    self.db.execute("update orders set status='FILLED' where id=?", (o["id"],))
                    self._event(now, "ORDER_FILLED", o["id"], cur.lastrowid, price=fill)
                    out["filled"] += 1
            p = self.open_position()
            if p:
                self._monitor(p, price, now, upper_band, lower_band, out)
            self.db.execute("commit")
        except Exception:
            self.db.execute("rollback")
            raise
        return out

    def _monitor(self, p, price, now, upper, lower, out):
        c, long = self.cfg, p["side"] == "LONG"
        stop = p["current_stop"]
        if (price <= stop) if long else (price >= stop):
            return self._close(p, price, now, "STOP", out)
        opp = upper if long else lower
        if opp is not None and ((price >= opp * (1 - c.touch_pct)) if long else (price <= opp * (1 + c.touch_pct))):
            return self._close(p, price, now, "OPPOSITE_BB_TOUCH", out)
        best = max(p["best_price"], price) if long else min(p["best_price"], price)
        trail = best * (1 - c.trail_pct) if long else best * (1 + c.trail_pct)
        new = max(stop, trail) if long else min(stop, trail)   # tighten only; never loosen
        if new != stop:
            out["stop_moved"] += 1
            self._event(now, "STOP_TIGHTENED", p["order_id"], p["id"], frm=stop, to=new)
        self.db.execute("update positions set best_price=?,current_stop=? where id=?", (best, new, p["id"]))

    def _close(self, p, price, now, reason, out):
        sign = 1 if p["side"] == "LONG" else -1
        gross = sign * (price - p["entry_price"]) * p["quantity"]
        fees = (p["entry_price"] + price) * p["quantity"] * self.cfg.fee_rate
        self.db.execute("update positions set status='CLOSED',closed_ts=?,exit_price=?,exit_reason=?,"
                        "gross_pnl=?,fees=?,net_pnl=? where id=?",
                        (now, price, reason, gross, fees, gross - fees, p["id"]))
        self._event(now, "POSITION_CLOSED", p["order_id"], p["id"], reason=reason, net=gross - fees)
        out["closed"] += 1

    def cancel_pending_on_cross(self, close_price, upper_band, lower_band, now):
        """A 4H close beyond the entry band by more than cross_pct invalidates the pending signal."""
        o = self.pending_order()
        if not o:
            return False
        c = self.cfg
        crossed = (close_price < lower_band * (1 - c.cross_pct)) if o["side"] == "LONG" \
            else (close_price > upper_band * (1 + c.cross_pct))
        if crossed:
            self.db.execute("update orders set status='CANCELLED',rejection_reason='BAND_CROSSED' where id=?", (o["id"],))
            self._event(now, "ORDER_CANCELLED_CROSS", o["id"], close=close_price)
        return crossed

    def journal(self):
        return [dict(r) for r in self.db.execute(
            "select p.id,p.side,p.entry_price,p.exit_price,p.quantity,p.initial_stop,p.current_stop,"
            "p.exit_reason,p.gross_pnl,p.fees,p.net_pnl,p.opened_ts,p.closed_ts,o.client_request_id "
            "from positions p join orders o on o.id=p.order_id where p.status='CLOSED' order by p.id")]
