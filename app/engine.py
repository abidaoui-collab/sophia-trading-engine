"""Sophia paper engine core. Paper only: no exchange client, no credentials, no real orders.

State lives in the Store (Postgres isolated schema in the pilot, SQLite in tests), so a new Engine
on the same store recovers pending orders, open positions, trail stage and the journal after a restart.
All time and price inputs are explicit, so runs are deterministic.
"""
import hashlib
import json
import math
from dataclasses import dataclass

from . import observations
from .store import Store
from .futures import PERP, SPOT, number
from .trade import MAINTENANCE, check_stop, liquidation

REAL_ORDERS_ENABLED = False  # hard-coded; there is no code path that places a real order


EXPIRY_CHOICES = (5, 15, 30, 60, 90)


@dataclass(frozen=True)
class Config:
    starting_equity: float = 1000.0
    max_equity_risk: float = 0.04      # fee-aware planned risk cap, fraction of equity
    max_leverage: float = 1.0          # notional <= equity
    fee_rate: float = 0.0005           # per side, on notional
    initial_stop_pct: float = 0.04     # initial stop distance from entry, immutable
    trail_pct: float = 0.015           # default trailing distance from the best price (tightens only)
    touch_trail_pct: float = 0.0075    # trailing distance once the opposite BB is touched
    cross_trail_pct: float = 0.0035    # tighter trailing distance once price crosses beyond the band
    expiry_minutes: int = 30           # pending limit lifetime; one of EXPIRY_CHOICES

    cooldown_seconds: int = 0  # Historical standalone simulations; live Pilot sets 30 minutes.

    def __post_init__(self):
        if self.expiry_minutes not in EXPIRY_CHOICES:
            raise ValueError(f"expiry_minutes must be one of {EXPIRY_CHOICES}")


SCHEMA = """
create table if not exists orders(
  id {PK}, client_request_id text unique not null,
  side text not null, limit_price {REAL} not null, quantity {REAL} not null,
  initial_stop {REAL} not null, status text not null,
  planned_risk {REAL} not null, equity_at_request {REAL} not null,
  created_ts {REAL} not null, expires_ts {REAL} not null, rejection_reason text, signal text);
create table if not exists positions(
  id {PK}, order_id bigint unique not null,
  side text not null, entry_price {REAL} not null, quantity {REAL} not null,
  initial_stop {REAL} not null, current_stop {REAL} not null, best_price {REAL} not null,
  trail_stage text not null default 'NONE',
  status text not null, opened_ts {REAL} not null, closed_ts {REAL}, exit_price {REAL},
  exit_reason text, gross_pnl {REAL}, fees {REAL}, net_pnl {REAL});
create table if not exists events(
  id {PK}, ts {REAL}, kind text, order_id bigint, position_id bigint, details text);
create table if not exists meta(k text primary key, v text)
"""


def request_id(symbol, side, candle_open_ts):
    """Deterministic identity: a retry of the same 4H signal maps to the same id."""
    return hashlib.sha256(f"{symbol}|{side}|{int(candle_open_ts)}".encode()).hexdigest()[:32]


class Engine:
    def __init__(self, target, cfg=Config(), schema="sophia_pilot"):
        self.cfg = cfg
        self.instrument, self.entries_enabled = SPOT, True
        self.entry_feed_ready = None
        self.s = Store(target, schema)
        self.s.ddl(SCHEMA)
        self.s.ddl(observations.SCHEMA)

    def close(self):
        self.s.close()

    # -- helpers
    def _event(self, ts, kind, order_id=None, position_id=None, **d):
        self.s.x("insert into events(ts,kind,order_id,position_id,details) values(?,?,?,?,?)",
                 (ts, kind, order_id, position_id, json.dumps(d, sort_keys=True)))

    def equity(self):
        n = self.s.one("select coalesce(sum(net_pnl),0) as n from positions where status='CLOSED'")["n"]
        return self.cfg.starting_equity + n

    def events(self, kind=None):
        if kind:
            return self.s.all("select * from events where kind=? order by id", (kind,))
        return self.s.all("select * from events order by id")

    def open_position(self):
        return self.s.one("select p.*, o.equity_at_request, o.signal as order_signal from positions p join orders o on o.id=p.order_id where p.status='OPEN'")

    def pending_order(self):
        return self.s.one("select * from orders where status='PENDING'")

    def cooldown_until(self):
        if not self.cfg.cooldown_seconds:
            return 0
        last = self.s.one("select max(closed_ts) as ts from positions where status='CLOSED'")["ts"]
        return last + self.cfg.cooldown_seconds if last is not None else 0

    def get_meta(self, k):
        r = self.s.one("select v from meta where k=?", (k,))
        return r["v"] if r else None

    def set_meta(self, k, v):
        self.s.x("insert into meta(k,v) values(?,?) on conflict(k) do update set v=excluded.v", (k, str(v)))

    @staticmethod
    def trade_instrument(row):
        data = json.loads(row.get('order_signal') or row.get('signal') or '{}')
        return data.get('instrument') or (data.get('approved_plan') or {}).get('instrument') or SPOT

    def activate_futures(self, ready=None):
        """Caller verified all futures feeds. Never revalue or migrate an occupied spot book."""
        self.s.begin()
        try:
            slot = self.open_position() or self.pending_order()
            if (slot and self.trade_instrument(slot) != PERP) or (ready and not ready()):
                self.s.commit()
                return False
            self.set_meta('instrument', PERP)
            self.s.commit()
            self.instrument, self.entries_enabled = PERP, True
            return True
        except Exception:
            self.s.rollback()
            raise

    def check_market(self, entry=False):
        if self.instrument != (self.get_meta('instrument') or SPOT) or (entry and not self.entries_enabled):
            raise ValueError('Instrument changed or migration pending; no new entry.')
        if entry and self.entry_feed_ready and not self.entry_feed_ready():
            raise ValueError('Futures market data stale after acquiring the book lock.')

    # -- order intake
    def submit(self, client_request_id, side, limit_price, stop, now, expiry_minutes=None, signal=None):
        """Idempotent: an existing client_request_id returns the stored order unchanged."""
        c = self.cfg
        if side not in ("LONG", "SHORT"):
            raise ValueError("side")
        self.s.begin()
        try:
            row = self.s.one("select * from orders where client_request_id=?", (client_request_id,))
            if row:
                self.s.commit()
                return {"order_id": row["id"], "status": row["status"], "idempotent": True}
            self.check_market(entry=True)
            signal = dict(signal or {}, instrument=self.instrument)
            eq = self.equity()
            ok = (stop < limit_price) if side == "LONG" else (stop > limit_price)
            if not ok or limit_price <= 0 or stop <= 0:
                return self._reject(client_request_id, side, limit_price, stop, 0, eq, now, "BAD_STOP_ORIENTATION")
            dist = abs(limit_price - stop)
            fee_per_unit = (limit_price + stop) * c.fee_rate     # entry and stop-exit fees
            qty = math.floor(min(eq * c.max_equity_risk / (dist + fee_per_unit),
                                 eq * c.max_leverage / limit_price) * 1e6) / 1e6
            risk = (dist + fee_per_unit) * qty
            if qty <= 0 or eq <= 0 or risk > eq * c.max_equity_risk + 1e-9 or qty * limit_price > eq * c.max_leverage + 1e-9:
                return self._reject(client_request_id, side, limit_price, stop, qty, eq, now, "RISK_CAP")
            if self.open_position() or self.pending_order():
                return self._reject(client_request_id, side, limit_price, stop, qty, eq, now, "POSITION_OR_PENDING_EXISTS")
            if now < self.cooldown_until():
                return self._reject(client_request_id, side, limit_price, stop, qty, eq, now, "COOLDOWN")
            em = c.expiry_minutes if expiry_minutes is None else expiry_minutes
            if em not in EXPIRY_CHOICES:
                raise ValueError(f"expiry_minutes must be one of {EXPIRY_CHOICES}")
            exp = now + 60 * em
            oid = self.s.one(
                "insert into orders(client_request_id,side,limit_price,quantity,initial_stop,status,"
                "planned_risk,equity_at_request,created_ts,expires_ts,signal) values(?,?,?,?,?,'PENDING',?,?,?,?,?) returning id",
                (client_request_id, side, limit_price, qty, stop, risk, eq, now, exp,
                 json.dumps(signal, sort_keys=True) if signal else None))["id"]
            self._event(now, "ORDER_PENDING", oid, qty=qty, risk=risk)
            self.s.commit()
            return {"order_id": oid, "status": "PENDING", "quantity": qty, "planned_risk": risk}
        except Exception:
            self.s.rollback()
            raise

    def approve(self, cid, validate):
        """Atomic receipt, plan, and optional market fill. validate reads a fresh quote AFTER the writer lock."""
        self.s.begin()
        try:
            old = self.s.one(
                "select id,status from orders where client_request_id=?", (cid,)
            )
            if old:
                self.s.commit()
                return dict(order_id=old["id"], status=old["status"], idempotent=True)
            values = validate()
            plan, mark, now = values[:3]  # executable last trade, not the exchange risk mark
            self.check_market(entry=True)
            if plan.get('instrument', SPOT) != self.instrument:
                raise ValueError('Reviewed instrument changed.')
            risk_mark = number(values[3]) if self.instrument == PERP else mark
            eq = self.equity()
            if (
                self.open_position()
                or self.pending_order()
                or now < self.cooldown_until()
            ):
                raise ValueError("Book occupied or cooldown active; review again.")
            if eq != plan["equity"] or not plan["issued"] <= now < plan["deadline"]:
                raise ValueError("Approval expired or equity changed; review again.")
            market = plan["order_type"] == "MARKET"
            side, stop, qty = plan["side"], plan["stop"], plan["quantity"]
            price = mark if market else plan["entry"]
            if market and not plan["low"] <= price <= plan["high"]:
                raise ValueError(
                    "Mark moved outside the approved window; review again."
                )
            if not market and (
                (side == "LONG" and price > mark) or (side == "SHORT" and price < mark)
            ):
                raise ValueError("Limit is no longer resting; review again.")
            risk = qty * (abs(price - stop) + plan["fee"] * (price + stop))
            cap = eq * self.cfg.max_leverage
            if plan.get('version') == 2:
                lev, allocation = plan['leverage'], plan['allocation_pct']
                if lev not in (1, 2, 3) or not 5 <= allocation <= 100:
                    raise ValueError('Invalid paper margin terms.')
                cap = eq * allocation / 100 * lev
                threshold = check_stop(price, stop, side, lev, plan['fee'], plan['maintenance'], plan['stop_buffer'])
                if self.instrument == PERP and (risk_mark-threshold)*(1 if side=='LONG' else -1) <= price*plan['stop_buffer']:
                    raise ValueError('Exchange mark too close to estimated liquidation.')
            if not (
                0 < qty * price <= cap + 1e-9
                and 0
                < risk
                <= min(plan["max_risk"], eq * self.cfg.max_equity_risk) + 1e-9
            ):
                raise ValueError("Risk or exposure exceeds approved limits.")
            oid = self.s.one(
                "insert into orders(client_request_id,side,limit_price,quantity,initial_stop,status,planned_risk,equity_at_request,created_ts,expires_ts,signal) values(?,?,?,?,?,'PENDING',?,?,?,?,?) returning id",
                (
                    cid,
                    side,
                    price,
                    qty,
                    stop,
                    risk,
                    eq,
                    now,
                    now + 60 * plan["expiry_minutes"],
                    json.dumps({"approved_plan": plan}, sort_keys=True),
                ),
            )["id"]
            self._event(now, "PLAN_APPROVED", oid, risk=risk, mode=plan["exit_mode"])
            if market:
                self._fill(self.pending_order(), now)
                self._monitor(
                    self.open_position(),
                    mark,
                    now,
                    plan["band"] if side == "LONG" else None,
                    plan["band"] if side == "SHORT" else None,
                    {"closed": 0, "stop_moved": 0}, risk_mark,
                )
            else:
                self._event(now, "ORDER_PENDING", oid, qty=qty, risk=risk)
            self.s.commit()
            return dict(
                order_id=oid, status="FILLED" if market else "PENDING", idempotent=False
            )
        except Exception:
            self.s.rollback()
            raise

    def _fill(self, o, now):
        fill = o["limit_price"]
        pid = self.s.one(
            "insert into positions(order_id,side,entry_price,quantity,initial_stop,current_stop,best_price,status,opened_ts) values(?,?,?,?,?,?,?,'OPEN',?) returning id",
            (
                o["id"],
                o["side"],
                fill,
                o["quantity"],
                o["initial_stop"],
                o["initial_stop"],
                fill,
                now,
            ),
        )["id"]
        self.s.x("update orders set status='FILLED' where id=?", (o["id"],))
        self._event(now, "ORDER_FILLED", o["id"], pid, price=fill, qty=o['quantity'], notional=fill*o['quantity'], entry_fee=fill*o['quantity']*(json.loads(o.get('signal') or '{}').get('approved_plan') or {}).get('fee',self.cfg.fee_rate), reason='Paper fill')

    def _reject(self, cid, side, lp, stop, qty, eq, now, reason):
        oid = self.s.one(
            "insert into orders(client_request_id,side,limit_price,quantity,initial_stop,status,planned_risk,"
            "equity_at_request,created_ts,expires_ts,rejection_reason) values(?,?,?,?,?,'REJECTED',0,?,?,?,?) returning id",
            (cid, side, lp, qty, stop, eq, now, now, reason))["id"]
        self._event(now, "ORDER_REJECTED", oid, reason=reason)
        self.s.commit()
        return {"order_id": oid, "status": "REJECTED", "reason": reason}

    # -- monitoring: one tick = expiry, fill, then the position monitor on the SAME price
    def tick(self, price, now, upper_band=None, lower_band=None, *, risk_mark=None, mark_only=False):
        out = {"expired": 0, "filled": 0, "closed": 0, "stop_moved": 0}
        self.s.begin()
        try:
            self.check_market()
            if self.instrument == PERP:
                risk_mark = number(risk_mark)
            if self.get_meta('gap_order'):
                self.s.x("delete from meta where k='gap_order'")
            o = self.pending_order()
            if o and self.trade_instrument(o) != self.instrument:
                raise ValueError('Pending instrument mismatch')
            if o and now >= o['created_ts']:
                if now >= o["expires_ts"]:
                    self.s.x("update orders set status='EXPIRED' where id=?", (o["id"],))
                    self._event(now, "ORDER_EXPIRED", o["id"], reason='Pending lifetime elapsed', net=0); out["expired"] += 1
                elif not mark_only and ((price <= o['limit_price']) if o['side'] == 'LONG' else (price >= o['limit_price'])):
                    self._fill(o, now)
                    out["filled"] += 1
            p = self.open_position()
            if p and now >= p['opened_ts']:
                if self.trade_instrument(p) != self.instrument:
                    raise ValueError('Position instrument mismatch')
                self._monitor(p, price, now, upper_band, lower_band, out, risk_mark, mark_only)
            self.s.commit()
        except Exception:
            self.s.rollback()
            raise
        return out

    def cancel(self, oid, now):
        self.s.begin()
        try:
            order = self.s.one('select status,expires_ts from orders where id=?', (oid,))
            if not order or order['status'] not in ('PENDING','CANCELLED','EXPIRED'):
                raise ValueError('Order is not pending.')
            status = order['status']
            if status == 'PENDING':
                expired = now >= order['expires_ts']
                status = 'EXPIRED' if expired else 'CANCELLED'
                self.s.x('update orders set status=? where id=?', (status,oid))
                self._event(now,'ORDER_'+status,oid,reason='Pending lifetime elapsed' if expired else 'Operator cancelled unfilled limit',net=0)
            self.s.commit()
            return dict(order_id=oid,status=status)
        except Exception:
            self.s.rollback()
            raise

    def feed_gap(self, now, reason):
        self.s.begin()
        try:
            p = self.open_position()
            o = None if p else self.pending_order()
            oid = p['order_id'] if p else o['id'] if o else None
            if oid and self.get_meta('gap_order') != str(oid):
                self._event(now,'FEED_GAP',oid,p['id'] if p else None,reason=reason)
                self.set_meta('gap_order', oid)
            self.s.commit()
        except Exception:
            self.s.rollback()
            raise

    def emergency_close(self, position_id, price, now):
        """The position ID is the idempotency key: never close a successor position."""
        if not math.isfinite(price) or price <= 0:
            raise ValueError('No valid mark')
        self.s.begin()
        try:
            p = self.s.one('select p.*,o.equity_at_request,o.signal as order_signal from positions p join orders o on o.id=p.order_id where p.id=?', (position_id,))
            if not p:
                raise LookupError('Position not found')
            if p['status'] == 'OPEN':
                self.check_market()
                if self.trade_instrument(p) != self.instrument:
                    raise ValueError('Position instrument mismatch')
                observations.observe(self,p,price,now)
                self._close(p, price, now, 'EMERGENCY_CLOSE', {'closed': 0})
            self.s.commit()
            return {'position_id': position_id, 'status': 'CLOSED', 'idempotent': p['status'] != 'OPEN'}
        except Exception:
            self.s.rollback()
            raise

    def _monitor(self, p, price, now, upper, lower, out, risk_mark=None, mark_only=False):
        if not mark_only:
            observations.observe(self,p,price,now)
        c, long = self.cfg, p["side"] == "LONG"
        stop = p["current_stop"]
        plan = self.position_plan(p)
        if self.instrument == PERP or (plan and plan.get('version') == 2):
            terms = plan or {}
            liq = liquidation(p['entry_price'], p['side'], terms.get('leverage',1), terms.get('fee',c.fee_rate), terms.get('maintenance',MAINTENANCE))
            risk = price if self.instrument == SPOT else number(risk_mark)
            if (risk <= liq if long else risk >= liq):
                return self._close(p, risk, now, 'PAPER_LIQUIDATION', out)
        if mark_only:
            return
        if (price <= stop) if long else (price >= stop):
            return self._close(p, price, now, "STOP", out)
        if plan and plan['exit_mode']=='FIXED':
            target = plan['target']
            if (long and price >= target) or (not long and price <= target):
                return self._close(p,target,now,'FIXED_TARGET',out)
            return  # fixed bracket: initial SL, no trailing
        best = max(p["best_price"], price) if long else min(p["best_price"], price)
        stage = p["trail_stage"]
        if plan and plan.get('version') == 2:
            trigger = p['entry_price'] * (1 + (1 if long else -1) * plan['activation_pct'])
            if (best < trigger if long else best > trigger):
                if best != p['best_price']:
                    self.s.x('update positions set best_price=? where id=?', (best, p['id']))
                return
            if (p['best_price'] < trigger if long else p['best_price'] > trigger):
                self._event(now, 'TRAIL_ACTIVATED', p['order_id'], p['id'], reason='1% favorable move', price=price, net=self.net_at(p,price))
        opp = upper if long else lower
        if opp is not None:
            touched = price >= opp if long else price <= opp
            crossed = price > opp if long else price < opp
            if crossed and stage != "CROSSED":
                stage = "CROSSED"      # latches; never reverts
            elif touched and stage == "NONE":
                stage = "TOUCHED"
            if stage != p["trail_stage"]:
                self._event(now, "TRAIL_STAGE", p["order_id"], p["id"], frm=p["trail_stage"], to=stage, price=price, band=opp, net=self.net_at(p,price), reason='Beyond opposite completed band' if crossed else 'At opposite completed band')
        trails = plan['trails'] if plan else (c.trail_pct, c.touch_trail_pct, c.cross_trail_pct)
        d = trails[('NONE','TOUCHED','CROSSED').index(stage)]
        trail = best * (1 - d) if long else best * (1 + d)
        new = max(stop, trail) if long else min(stop, trail)       # tighten only; never loosen
        if new != stop:
            out["stop_moved"] += 1
            self._event(now, "STOP_TIGHTENED", p["order_id"], p["id"], frm=stop, to=new, stage=stage, stop_net=self.net_at(p,new), reason='Tighten from favorable extreme')
        self.s.x("update positions set best_price=?,current_stop=?,trail_stage=? where id=?", (best, new, stage, p["id"]))

    def net_at(self, p, price):
        fee = (self.position_plan(p) or {}).get('fee', self.cfg.fee_rate)
        return p['quantity'] * ((1 if p['side']=='LONG' else -1)*(price-p['entry_price']) - fee*(price+p['entry_price']))

    @staticmethod
    def position_plan(p):
        return json.loads(p.get('order_signal') or '{}').get('approved_plan') if p else None

    def _close(self, p, price, now, reason, out):
        sign = 1 if p["side"] == "LONG" else -1
        gross = sign * (price - p["entry_price"]) * p["quantity"]
        plan = self.position_plan(p)
        fees = (p["entry_price"] + price) * p["quantity"] * (plan['fee'] if plan else self.cfg.fee_rate)
        net = gross - fees
        if (plan and plan.get('version') == 2) or self.instrument == PERP:
            # Paper isolated collateral is the maximum debit, including gap fills.
            net = max(self.net_at(p,price), -p['entry_price'] * p['quantity'] / (plan or {}).get('leverage', 1))
        reason = "TRAILING_STOP" if reason == "STOP" and p["current_stop"] != p["initial_stop"] else reason
        self.s.x("update positions set status='CLOSED',closed_ts=?,exit_price=?,exit_reason=?,"
                 "gross_pnl=?,fees=?,net_pnl=? where id=?", (now, price, reason, gross, fees, net, p["id"]))
        self._event(now, "POSITION_CLOSED", p["order_id"], p["id"], reason=reason, price=price, gross=gross, fees=fees, net=net, isolated_credit=max(0,net-(gross-fees)))
        if self.cfg.cooldown_seconds:
            self._event(now, 'COOLDOWN_STARTED', p['order_id'], p['id'], reason=reason, until=now+self.cfg.cooldown_seconds, net=net)
        outcome = observations.stats(self.s,dict(p,net_pnl=net))
        self.s.x('insert into observed_outcomes(position_id,summary) values(?,?)',(p['id'], json.dumps(outcome)))
        out["closed"] += 1

    def journal(self):
        rows = self.s.all(
            "select o.signal,p.id,p.side,p.entry_price,p.exit_price,p.quantity,p.initial_stop,p.current_stop,p.trail_stage,"
            "p.exit_reason,p.gross_pnl,p.fees,p.net_pnl,p.opened_ts,p.closed_ts,o.client_request_id "
            "from positions p join orders o on o.id=p.order_id where p.status='CLOSED' order by p.id")
        for row in rows:
            row['instrument'] = self.trade_instrument(row)
            row.pop('signal')
        return rows
