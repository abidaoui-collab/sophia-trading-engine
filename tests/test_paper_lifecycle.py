import math, os, tempfile, unittest
from app.engine import Engine, Config, request_id, REAL_ORDERS_ENABLED
from app.strategy import on_closed_4h, bands

T0 = 1_700_000_000.0

class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(); self.path = os.path.join(self.d, "iso.db")  # isolated test data
        self.e = Engine(self.path)
    def tearDown(self): self.e.close()

class Lifecycle(Base):
    def test_real_orders_disabled(self):
        self.assertFalse(REAL_ORDERS_ENABLED)

    def test_long_full_lifecycle_trail_and_net_pnl(self):
        r = self.e.submit("L1", "LONG", 100.0, 98.5, T0)
        self.assertEqual(r["status"], "PENDING")
        # risk cap: planned risk (incl. fees) <= 4% of 10000 and uses the cap almost fully
        self.assertLessEqual(r["planned_risk"], 400.0 + 1e-9); self.assertGreater(r["planned_risk"], 399.9)
        q = r["quantity"]
        self.assertEqual(self.e.tick(100.5, T0 + 60)["filled"], 0)       # above limit: no fill
        o = self.e.tick(100.0, T0 + 120)                                  # fill + monitor in same tick
        self.assertEqual(o["filled"], 1)
        p = self.e.open_position()
        self.assertEqual(p["initial_stop"], 98.5); self.assertEqual(p["current_stop"], 98.5)
        self.e.tick(110.0, T0 + 180)                                      # trail: 110*0.985 = 108.35
        p = self.e.open_position()
        self.assertAlmostEqual(p["current_stop"], 108.35); self.assertEqual(p["initial_stop"], 98.5)
        self.e.tick(109.0, T0 + 240)                                      # pullback above stop: stop must not loosen
        self.assertAlmostEqual(self.e.open_position()["current_stop"], 108.35)
        out = self.e.tick(108.0, T0 + 300)                                # <= stop -> exit
        self.assertEqual(out["closed"], 1); self.assertIsNone(self.e.open_position())
        j = self.e.journal()[0]
        gross = (108.0 - 100.0) * q; fees = (100.0 + 108.0) * q * 0.0005
        self.assertEqual(j["exit_reason"], "STOP")
        self.assertAlmostEqual(j["gross_pnl"], gross); self.assertAlmostEqual(j["fees"], fees)
        self.assertAlmostEqual(j["net_pnl"], gross - fees); self.assertAlmostEqual(self.e.equity(), 10000 + gross - fees)
        print("LONG journal:", {k: round(v, 4) if isinstance(v, float) else v for k, v in j.items()})

    def test_short_lifecycle_opposite_bb_touch_075pct(self):
        r = self.e.submit("S1", "SHORT", 200.0, 203.0, T0); q = r["quantity"]
        self.assertEqual(self.e.tick(200.0, T0 + 60, 180.0, 150.0)["filled"], 1)
        lower = 150.0                                  # touch zone: price <= 150*1.0075 = 151.125
        self.assertEqual(self.e.tick(151.2, T0 + 120, 180.0, lower)["closed"], 0)   # just outside 0.75%
        self.assertAlmostEqual(self.e.open_position()["current_stop"], 151.2 * 1.015)  # tightened
        self.assertEqual(self.e.tick(151.1, T0 + 180, 180.0, lower)["closed"], 1)   # inside -> exit
        j = self.e.journal()[0]
        self.assertEqual(j["exit_reason"], "OPPOSITE_BB_TOUCH")
        self.assertAlmostEqual(j["net_pnl"], (200.0 - 151.1) * q - (200.0 + 151.1) * q * 0.0005)
        self.assertGreater(j["net_pnl"], 0)
        print("SHORT journal:", {k: round(v, 4) if isinstance(v, float) else v for k, v in j.items()})

    def test_short_stop_loss_net_negative(self):
        q = self.e.submit("S2", "SHORT", 200.0, 203.0, T0)["quantity"]
        self.e.tick(200.0, T0 + 60)
        self.e.tick(203.0, T0 + 120)                 # stop touched exactly: loss == 4% cap (fees incl.)
        j = self.e.journal()[0]
        self.assertEqual(j["exit_reason"], "STOP"); self.assertLess(j["net_pnl"], 0)
        self.assertAlmostEqual(j["net_pnl"], -400.0, delta=0.01)
        print("SHORT stop-loss net:", round(j["net_pnl"], 4), "of equity 10000")

    def test_opposite_touch_long(self):
        self.e.submit("L2", "LONG", 100.0, 98.5, T0); self.e.tick(100.0, T0 + 60, 120.0, 90.0)
        self.assertEqual(self.e.tick(119.0, T0 + 120, 120.0, 90.0)["closed"], 0)   # 120*0.9925=119.1
        self.assertEqual(self.e.tick(119.2, T0 + 180, 120.0, 90.0)["closed"], 1)
        self.assertEqual(self.e.journal()[0]["exit_reason"], "OPPOSITE_BB_TOUCH")

    def test_immutable_initial_stop_never_loosens(self):
        self.e.submit("L3", "LONG", 100.0, 98.5, T0); self.e.tick(100.0, T0 + 60)
        for i, px in enumerate([103, 106, 105, 107, 106.5, 106.9], 2):
            self.e.tick(float(px), T0 + 60 * i)
            p = self.e.open_position()
            self.assertEqual(p["initial_stop"], 98.5)
        stops = [ev for ev in self.e.events("STOP_TIGHTENED")]
        import json
        seq = [json.loads(s["details"])["to"] for s in stops]
        self.assertEqual(seq, sorted(seq))

    def test_risk_cap_rejects_and_sizes(self):
        # leverage cap binds with a tight stop: 3x equity notional max
        r = self.e.submit("T1", "LONG", 100.0, 99.99, T0)
        self.assertLessEqual(r["quantity"] * 100.0, 30000.0 + 1e-6)
        self.assertEqual(self.e.submit("T2", "LONG", 100.0, 101.0, T0)["reason"], "BAD_STOP_ORIENTATION")
        self.assertEqual(self.e.submit("T3", "LONG", 100.0, 98.0, T0)["reason"], "POSITION_OR_PENDING_EXISTS")

    def test_expiry(self):
        self.e.submit("E1", "LONG", 100.0, 98.5, T0)
        self.assertEqual(self.e.tick(101.0, T0 + 240 * 60 - 1)["expired"], 0)
        self.assertEqual(self.e.tick(100.0, T0 + 240 * 60)["expired"], 1)    # at expiry, no fill even at limit
        self.assertIsNone(self.e.open_position()); self.assertIsNone(self.e.pending_order())
        self.assertEqual(self.e.events("ORDER_EXPIRED")[0]["kind"], "ORDER_EXPIRED")

    def test_idempotent_retry(self):
        a = self.e.submit("I1", "LONG", 100.0, 98.5, T0)
        b = self.e.submit("I1", "LONG", 100.0, 98.5, T0 + 5)     # API retry
        c = self.e.submit("I1", "LONG", 101.0, 99.0, T0 + 9)     # retry with drifted payload: still same order
        self.assertTrue(b["idempotent"] and c["idempotent"]); self.assertEqual(a["order_id"], b["order_id"])
        self.assertEqual(self.e.db.execute("select count(*) from orders").fetchone()[0], 1)
        self.e.tick(100.0, T0 + 60)
        d = self.e.submit("I1", "LONG", 100.0, 98.5, T0 + 70)    # retry after fill: no second order
        self.assertEqual(d["status"], "FILLED"); self.assertEqual(self.e.db.execute("select count(*) from positions").fetchone()[0], 1)
        self.assertEqual(request_id("ETHUSDT", "LONG", 5), request_id("ETHUSDT", "LONG", 5))
        self.assertNotEqual(request_id("ETHUSDT", "LONG", 5), request_id("ETHUSDT", "SHORT", 5))

    def test_restart_recovery_pending_and_open(self):
        self.e.submit("R1", "LONG", 100.0, 98.5, T0); self.e.close()
        self.e = Engine(self.path)                                 # restart 1: pending survives
        self.assertEqual(self.e.pending_order()["client_request_id"], "R1")
        self.assertEqual(self.e.tick(100.0, T0 + 60)["filled"], 1)
        self.e.tick(110.0, T0 + 120); self.e.close()
        self.e = Engine(self.path)                                 # restart 2: open position + trailed stop survive
        p = self.e.open_position()
        self.assertAlmostEqual(p["current_stop"], 108.35); self.assertEqual(p["initial_stop"], 98.5)
        self.assertEqual(self.e.submit("R1", "LONG", 100.0, 98.5, T0 + 130)["idempotent"], True)
        self.assertEqual(self.e.tick(108.0, T0 + 180)["closed"], 1)
        self.e.close(); self.e = Engine(self.path)                 # restart 3: journal survives
        self.assertEqual(len(self.e.journal()), 1)

class Strategy4H(Base):
    def candles(self, last):
        base = [{"open_ts": T0 + i * 14400, "high": 101 + (i % 2), "low": 99 - (i % 2),
                 "close": 100 + (1 if i % 2 else -1)} for i in range(19)]
        return base + [dict(open_ts=T0 + 19 * 14400, **last)]

    def test_long_signal_touch_and_idempotent_retry(self):
        cs = self.candles(dict(high=100.5, low=96.0, close=98.0))
        up, mid, lo = bands([c["close"] for c in cs])
        cs[-1]["low"] = lo * 0.999; cs[-1]["close"] = lo * 1.001
        up, mid, lo = bands([c["close"] for c in cs])
        cs[-1]["low"] = lo * 0.999
        now = T0 + 20 * 14400
        r = on_closed_4h(self.e, "ETHUSDT", cs, now)
        self.assertEqual((r["side"], r["status"]), ("LONG", "PENDING"))
        r2 = on_closed_4h(self.e, "ETHUSDT", cs, now + 30)            # retry of same candle
        self.assertTrue(r2["idempotent"])
        self.assertEqual(self.e.pending_order()["limit_price"], lo)

    def test_short_signal_then_full_cycle_to_lower_band(self):
        cs = self.candles(dict(high=0, low=0, close=0))
        up, _, lo = bands([c["close"] for c in cs[:-1]] + [100.0])
        cs[-1].update(high=up * 1.001, low=99.0, close=100.0)
        up, mid, lo = bands([c["close"] for c in cs])
        cs[-1].update(high=up * 1.001, close=up * 0.999)
        up, mid, lo = bands([c["close"] for c in cs])
        r = on_closed_4h(self.e, "ETHUSDT", cs, T0 + 20 * 14400)
        self.assertEqual(r["side"], "SHORT")
        self.assertEqual(self.e.tick(up, T0 + 20 * 14400 + 60, up, lo)["filled"], 1)
        self.assertEqual(self.e.tick(lo * 1.005, T0 + 20 * 14400 + 120, up, lo)["closed"], 1)
        j = self.e.journal()[0]; self.assertEqual(j["exit_reason"], "OPPOSITE_BB_TOUCH"); self.assertGreater(j["net_pnl"], 0)

    def test_cross_035_cancels_pending(self):
        self.e.submit("C1", "LONG", 100.0, 98.5, T0)
        self.assertFalse(self.e.cancel_pending_on_cross(99.7, 110.0, 100.0, T0 + 1))   # 0.3% beyond: ok
        self.assertTrue(self.e.cancel_pending_on_cross(99.6, 110.0, 100.0, T0 + 2))    # 0.4% beyond: cancelled
        self.assertIsNone(self.e.pending_order())
        self.e.submit("C2", "SHORT", 110.0, 111.65, T0 + 3)
        self.assertFalse(self.e.cancel_pending_on_cross(110.3, 110.0, 100.0, T0 + 4))
        self.assertTrue(self.e.cancel_pending_on_cross(110.4, 110.0, 100.0, T0 + 5))

    def test_no_signal_mid_range(self):
        cs = self.candles(dict(high=101, low=99, close=100))
        self.assertIsNone(on_closed_4h(self.e, "ETHUSDT", cs, T0))

if __name__ == "__main__":
    unittest.main(verbosity=2)
