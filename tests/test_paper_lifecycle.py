import json, os, tempfile, unittest, uuid
from app.engine import Engine, Config, request_id, REAL_ORDERS_ENABLED
from app.strategy import evaluate, on_closed_4h, Params
from app.pilot import Pilot
from tests.helpers import T0, long_setup_candles, mirror

PG = os.getenv("TEST_PG_URL")
BACKENDS = ["sqlite"] + (["pg"] if PG else [])


class Base(unittest.TestCase):
    backend = "sqlite"
    def setUp(self):
        if self.backend == "pg":
            self.schema = "t_" + uuid.uuid4().hex[:12]           # isolated test schema, dropped afterwards
            self.target = PG
        else:
            self.schema = "x"; self.target = os.path.join(tempfile.mkdtemp(), "iso.db")
        self.e = Engine(self.target, Config(), self.schema)
    def reopen(self):
        self.e.close(); self.e = Engine(self.target, Config(), self.schema)
    def tearDown(self):
        self.e.close()
        if self.backend == "pg":
            import psycopg
            with psycopg.connect(PG, autocommit=True) as c:
                c.execute(f'drop schema "{self.schema}" cascade')


class Lifecycle(Base):
    def test_real_orders_disabled(self):
        self.assertFalse(REAL_ORDERS_ENABLED)
        self.assertEqual(Config().starting_equity, 1000.0); self.assertEqual(Config().max_leverage, 1.0)

    def test_sizing_risk_cap_and_notional(self):
        r = self.e.submit("A", "LONG", 100.0, 96.0, T0)
        q = r["quantity"]
        self.assertLessEqual(r["planned_risk"], 40.0 + 1e-9); self.assertGreater(r["planned_risk"], 39.99)
        self.assertLessEqual(q * 100.0, 1000.0)                       # 1x: notional <= equity
        self.assertAlmostEqual(q, 40 / (4 + 196 * 0.0005), places=5)
        self.assertEqual(self.e.submit("B", "LONG", 100.0, 101.0, T0)["reason"], "BAD_STOP_ORIENTATION")
        self.assertEqual(self.e.submit("C", "LONG", 100.0, 96.0, T0)["reason"], "POSITION_OR_PENDING_EXISTS")

    def test_tight_stop_is_capped_by_1x_notional(self):
        r = self.e.submit("A", "LONG", 100.0, 99.9, T0)
        self.assertLessEqual(r["quantity"] * 100.0, 1000.0 + 1e-9)

    def test_long_lifecycle_touch_then_cross_trail(self):
        q = self.e.submit("L1", "LONG", 100.0, 96.0, T0)["quantity"]
        UP, LO = 110.0, 90.0
        self.assertEqual(self.e.tick(100.5, T0 + 60, UP, LO)["filled"], 0)
        self.assertEqual(self.e.tick(100.0, T0 + 120, UP, LO)["filled"], 1)
        p = self.e.open_position(); self.assertEqual((p["initial_stop"], p["current_stop"], p["trail_stage"]), (96.0, 96.0, "NONE"))
        self.e.tick(109.9, T0 + 180, UP, LO)
        p = self.e.open_position(); self.assertEqual((p["current_stop"], p["trail_stage"]), (96.0, "NONE"))   # no trail before touch
        self.e.tick(110.0, T0 + 240, UP, LO)                               # touch -> 0.75%
        p = self.e.open_position(); self.assertEqual(p["trail_stage"], "TOUCHED"); self.assertAlmostEqual(p["current_stop"], 110 * 0.9925)
        self.e.tick(109.5, T0 + 300, UP, LO)                               # pullback: no loosen, stage latched
        p = self.e.open_position(); self.assertEqual(p["trail_stage"], "TOUCHED"); self.assertAlmostEqual(p["current_stop"], 110 * 0.9925)
        self.e.tick(110.5, T0 + 360, UP, LO)                               # cross -> 0.35%
        p = self.e.open_position(); self.assertEqual(p["trail_stage"], "CROSSED"); self.assertAlmostEqual(p["current_stop"], 110.5 * 0.9965)
        self.e.tick(112.0, T0 + 420, UP, LO)
        self.assertAlmostEqual(self.e.open_position()["current_stop"], 112 * 0.9965)
        self.assertEqual(self.e.open_position()["initial_stop"], 96.0)     # immutable
        self.assertEqual(self.e.tick(111.6, T0 + 480, UP, LO)["closed"], 1)
        j = self.e.journal()[0]
        gross = 11.6 * q; fees = (100 + 111.6) * q * 0.0005
        self.assertEqual(j["exit_reason"], "TRAILING_STOP")
        self.assertAlmostEqual(j["net_pnl"], gross - fees); self.assertAlmostEqual(j["fees"], fees)
        self.assertAlmostEqual(self.e.equity(), 1000 + gross - fees)
        print("LONG journal:", {k: round(v, 4) if isinstance(v, float) else v for k, v in j.items()})

    def test_short_lifecycle_mirrored(self):
        q = self.e.submit("S1", "SHORT", 100.0, 104.0, T0)["quantity"]
        UP, LO = 110.0, 90.0
        self.assertEqual(self.e.tick(100.0, T0 + 60, UP, LO)["filled"], 1)
        self.e.tick(90.0, T0 + 120, UP, LO)
        p = self.e.open_position(); self.assertEqual(p["trail_stage"], "TOUCHED"); self.assertAlmostEqual(p["current_stop"], 90 * 1.0075)
        self.e.tick(89.5, T0 + 180, UP, LO)
        p = self.e.open_position(); self.assertEqual(p["trail_stage"], "CROSSED"); self.assertAlmostEqual(p["current_stop"], 89.5 * 1.0035)
        self.e.tick(89.0, T0 + 240, UP, LO)
        self.assertAlmostEqual(self.e.open_position()["current_stop"], 89 * 1.0035)
        self.assertEqual(self.e.tick(89.4, T0 + 300, UP, LO)["closed"], 1)
        j = self.e.journal()[0]
        self.assertEqual(j["exit_reason"], "TRAILING_STOP")
        self.assertAlmostEqual(j["net_pnl"], 10.6 * q - (100 + 89.4) * q * 0.0005)
        self.assertEqual(j["initial_stop"], 104.0)
        print("SHORT journal:", {k: round(v, 4) if isinstance(v, float) else v for k, v in j.items()})

    def test_initial_stop_loss_is_fee_aware_4pct_and_gap_not_capped(self):
        self.e.submit("S2", "SHORT", 100.0, 104.0, T0); self.e.tick(100.0, T0 + 60)
        self.e.tick(104.0, T0 + 120)
        j = self.e.journal()[0]
        self.assertEqual(j["exit_reason"], "STOP"); self.assertAlmostEqual(j["net_pnl"], -40.0, delta=0.01)
        # after the loss equity is 960: next order sizes off 960
        r = self.e.submit("S3", "LONG", 100.0, 96.0, T0 + 200)
        self.assertAlmostEqual(r["planned_risk"], 960 * 0.04, delta=0.01)

    def test_gap_through_stop_can_exceed_cap(self):
        self.e.submit("G", "LONG", 100.0, 96.0, T0); self.e.tick(100.0, T0 + 60)
        self.e.tick(94.0, T0 + 120)                       # gap: fills at market, loss > 4% (not capped)
        self.assertLess(self.e.journal()[0]["net_pnl"], -40.0)

    def test_expiry_and_no_invented_cancel(self):
        self.e.submit("E1", "LONG", 100.0, 96.0, T0)
        self.assertEqual(self.e.tick(150.0, T0 + 3600, 160.0, 90.0)["expired"], 0)   # price far away: still pending
        self.assertIsNotNone(self.e.pending_order())
        self.assertEqual(self.e.tick(101.0, T0 + 240 * 60 - 1)["expired"], 0)
        self.assertEqual(self.e.tick(100.0, T0 + 240 * 60)["expired"], 1)            # at expiry: no fill even at limit
        self.assertIsNone(self.e.open_position()); self.assertEqual(len(self.e.events("ORDER_EXPIRED")), 1)

    def test_idempotent_retry(self):
        a = self.e.submit("I1", "LONG", 100.0, 96.0, T0)
        b = self.e.submit("I1", "LONG", 100.0, 96.0, T0 + 5)
        c = self.e.submit("I1", "LONG", 101.0, 97.0, T0 + 9)     # drifted payload: same order
        self.assertTrue(b["idempotent"] and c["idempotent"]); self.assertEqual(a["order_id"], b["order_id"])
        self.assertEqual(self.e.s.one("select count(*) as n from orders")["n"], 1)
        self.e.tick(100.0, T0 + 60)
        d = self.e.submit("I1", "LONG", 100.0, 96.0, T0 + 70)
        self.assertEqual(d["status"], "FILLED"); self.assertEqual(self.e.s.one("select count(*) as n from positions")["n"], 1)
        self.assertEqual(request_id("ETHUSDT", "LONG", 5), request_id("ETHUSDT", "LONG", 5))
        self.assertNotEqual(request_id("ETHUSDT", "LONG", 5), request_id("ETHUSDT", "SHORT", 5))

    def test_restart_recovery_pending_open_stage_journal(self):
        UP, LO = 110.0, 90.0
        self.e.submit("R1", "LONG", 100.0, 96.0, T0); self.reopen()
        self.assertEqual(self.e.pending_order()["client_request_id"], "R1")
        self.assertEqual(self.e.tick(100.0, T0 + 60, UP, LO)["filled"], 1)
        self.e.tick(110.0, T0 + 120, UP, LO); self.reopen()
        p = self.e.open_position()
        self.assertEqual((p["trail_stage"], p["initial_stop"]), ("TOUCHED", 96.0)); self.assertAlmostEqual(p["current_stop"], 110 * 0.9925)
        self.assertTrue(self.e.submit("R1", "LONG", 100.0, 96.0, T0 + 130)["idempotent"])
        self.e.tick(110.5, T0 + 140, UP, LO); self.reopen()
        self.assertEqual(self.e.open_position()["trail_stage"], "CROSSED")     # latched across restart
        self.assertEqual(self.e.tick(109.0, T0 + 180, UP, LO)["closed"], 1); self.reopen()
        self.assertEqual(len(self.e.journal()), 1); self.assertIsNone(self.e.open_position())


class Strategy(Base):
    def test_long_all_gates_and_idempotent_submit(self):
        cs = long_setup_candles()
        sig = evaluate(cs); self.assertEqual(sig["side"], "LONG"); self.assertTrue(all(sig["gates"].values()))
        r = on_closed_4h(self.e, "ETHUSDT", cs, T0 + 1)
        self.assertEqual((r["side"], r["status"]), ("LONG", "PENDING"))
        self.assertTrue(on_closed_4h(self.e, "ETHUSDT", cs, T0 + 2)["idempotent"])
        o = self.e.pending_order(); self.assertAlmostEqual(o["initial_stop"], o["limit_price"] * 0.96)
        self.assertEqual(sorted(json.loads(o["signal"])["gates"]), ["bb_touch", "confirmation", "hammer", "rsi_reversal", "rsi_threshold"])

    def test_short_mirror(self):
        sig = evaluate(mirror(long_setup_candles())); self.assertEqual(sig["side"], "SHORT"); self.assertTrue(all(sig["gates"].values()))
        r = on_closed_4h(self.e, "ETHUSDT", mirror(long_setup_candles()), T0 + 1)
        self.assertEqual((r["side"], r["status"]), ("SHORT", "PENDING"))
        self.assertAlmostEqual(self.e.pending_order()["initial_stop"], self.e.pending_order()["limit_price"] * 1.04)

    def test_each_gate_blocks(self):
        for fn in (lambda x: x, mirror):
            long = fn is not mirror; side = "LONG" if long else "SHORT"
            base = fn(long_setup_candles())
            self.assertTrue(all(evaluate(base, detail=True)[side].values()))
            def gate(m, name, p=Params()):
                g = evaluate(m, p, detail=True)[side]
                self.assertFalse(g[name], name); self.assertIsNone(evaluate(m, p))
            gate(base, "rsi_threshold", Params(rsi_long_max=-1.0, rsi_short_min=101.0))
            m = [dict(c) for c in base]                       # BB touch: extreme stops short of the band
            if long: m[-2]["low"] = m[-2]["open"] * 0.999
            else: m[-2]["high"] = m[-2]["open"] * 1.001
            gate(m, "bb_touch")
            m = [dict(c) for c in base]                       # hammer: fat body
            m[-2]["close"] = m[-2]["open"] * (0.97 if long else 1.03)
            gate(m, "hammer")
            m = [dict(c) for c in base]                       # confirmation: does not clear setup extreme
            m[-1]["close"] = m[-2]["high"] * 0.9999 if long else m[-2]["low"] * 1.0001
            gate(m, "confirmation")
            self.assertIsNone(evaluate(base[-30:]))           # too little history

    def test_rsi_reversal_gate_blocks_when_rsi_already_above_sma(self):
        cs, px = [], 2000.0
        for i in range(70):                                   # long rally keeps RSI-SMA high, then a short dip
            o = px; px = px * (1.01 if i < 55 else 0.985); c = px
            cs.append(dict(open_ts=T0 + i * 14400, open=o, high=max(o, c) * 1.002, low=min(o, c) * 0.998, close=c))
        s = cs[-1]; o = s["close"]
        cs.append(dict(open_ts=T0 + 70 * 14400, open=o, high=o * 1.0005, low=o * 0.9, close=o * 0.9995))
        cs.append(dict(open_ts=T0 + 71 * 14400, open=cs[-1]["close"], high=o * 1.02, low=o * 0.99, close=o * 1.01))
        g = evaluate(cs, detail=True)["LONG"]
        self.assertFalse(g["rsi_reversal"]); self.assertIsNone(evaluate(cs))


class PilotRuntime(Base):
    def make(self):
        self.cs = long_setup_candles(); self.price = [self.cs[-1]["close"]]; self.t = [T0 + 62 * 14400 + 5]
        return Pilot(self.target, self.schema, price_fn=lambda: self.price[0], candles_fn=lambda: self.cs, clock=lambda: self.t[0])

    def test_pilot_signal_fill_restart_no_duplicate(self):
        self.e.close()
        p = self.make(); out = p.step()
        self.assertEqual(out["filled"], 1)                            # limit at confirm close, price == close
        self.assertEqual(p.state["state"], "RUNNING")
        p.engine.close()
        p2 = self.make(); p2.step()                                   # "restart": same store
        self.assertEqual(p2.state["recovered"], {"open_position": True, "pending_order": False, "closed_trades": 0})
        self.assertEqual(p2.engine.s.one("select count(*) as n from orders")["n"], 1)    # candle not re-evaluated
        self.assertEqual(p2.engine.s.one("select count(*) as n from positions")["n"], 1)
        self.price[0] = 90.0; self.t[0] += 15; p2.step()               # below stop 1108 -> stop out
        self.assertEqual(len(p2.engine.journal()), 1); p2.engine.close()
        self.e = Engine(self.target, Config(), self.schema)

    def test_pilot_fails_closed_without_data(self):
        self.e.close()
        p = Pilot(self.target, self.schema, price_fn=lambda: (_ for _ in ()).throw(OSError("down")), candles_fn=lambda: [])
        with self.assertRaises(OSError): p.step()
        self.e = Engine(self.target, Config(), self.schema)


for cls in (Lifecycle, Strategy, PilotRuntime):
    if "pg" in BACKENDS:
        globals()[cls.__name__ + "PG"] = type(cls.__name__ + "PG", (cls,), {"backend": "pg"})

if __name__ == "__main__":
    unittest.main(verbosity=2)
