"""Dashboard contract tests use only a temporary SQLite file or a unique TEST_PG_URL schema."""

import os
import secrets
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.dashboard import chart, dashboard_router
from app.engine import Engine
from app.feed import FeedCore
from app.pilot import FOUR_H, Pilot
from app.strategy import evaluate
from tests.helpers import long_setup_candles, mirror


class Console(unittest.TestCase):
    backend = "sqlite"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.schema = "test_desk_" + uuid4().hex[:12]
        self.target = (
            os.environ["TEST_PG_URL"]
            if self.backend == "pg"
            else self.tmp.name + "/desk.db"
        )
        self.t = 100 * FOUR_H
        self.p = Pilot(self.target, self.schema, clock=lambda: self.t)
        self.p.start_engine()
        self.e = self.p.engine
        self.p.candles = [
            {"open_ts": i * FOUR_H, "open": 100, "close": 100, "low": 99, "high": 101}
            for i in range(100)
        ]
        self.p.state.update(state="RUNNING", last_tick_at=self.t, last_price=100)
        app = FastAPI()
        app.include_router(dashboard_router(lambda: self.p))
        self.client = TestClient(app, base_url="https://desk.test")
        self.addCleanup(self.client.close)
        self.operator, self.viewer = (
            secrets.token_urlsafe(32),
            secrets.token_urlsafe(32),
        )
        env = patch.dict(
            os.environ,
            SOPHIA_JOURNAL_API_TOKEN=self.viewer,
            SOPHIA_PILOT_OPERATOR_TOKEN=self.operator,
        )
        env.start()
        self.addCleanup(env.stop)
        self.h = {"origin": "https://desk.test", "x-sophia-action": "paper"}

    def tearDown(self):
        self.e.close()
        if self.backend == "pg":
            import psycopg

            with psycopg.connect(self.target, autocommit=True) as conn:
                conn.execute(f'drop schema "{self.schema}" cascade')

    def login(self, token):
        return self.client.post(
            "/dashboard/login",
            data={"token": token},
            headers=self.h,
            follow_redirects=False,
        )

    def order(self, **kw):
        return self.client.post(
            "/dashboard/limit",
            json={"request_id": str(uuid4()), "side": "LONG", "limit_price": 100, **kw},
            headers=self.h,
        )

    def test_preview_never_writes_and_custom_terms_do_not_execute(self):
        terms = dict(side="LONG", entry=99, stop=98, mode="band", desired_rr=2)

        def call(**extra):
            return self.client.post(
                "/dashboard/preview", headers=self.h, json={**terms, **extra}
            )

        self.assertEqual(call().status_code, 401)
        self.login(self.viewer)
        r = call().json()
        self.assertTrue(r["preview_only"])
        self.assertIn("Viewer access", r["blockers"])
        self.assertAlmostEqual(r["band"], 100)
        self.assertEqual(r["target"], 100)
        self.h["origin"] = "https://elsewhere.test"
        self.assertEqual(call().status_code, 403)
        self.h["origin"] = "https://desk.test"
        self.login(self.operator)
        self.assertEqual(call(equity=10000000).status_code, 422)
        self.assertEqual(
            call(entry=101, mode="ratio").json()["blockers"],
            ["LONG limit 101.0 must be at or below the server mark of 100 USDT."],
        )
        self.assertEqual(self.e.events(), [])
        self.assertIsNone(self.e.pending_order())
        self.assertEqual(self.order(stop=98, target=120).status_code, 422)
        self.assertEqual(self.order().json()["status"], "PENDING")
        self.e.tick(100, self.t)
        p = self.e.open_position()
        self.assertEqual(p["initial_stop"], 96)
        self.assertGreater(p["current_stop"], 96)
        self.assertIn("Book occupied", call().json()["blockers"])
        self.assertEqual(self.e.open_position(), p)
        kinds = {
            row["kind"] for row in self.client.get("/dashboard/state").json()["diary"]
        }
        self.assertTrue({"ORDER_FILLED", "STOP_TIGHTENED"} <= kinds)
        self.t += 100
        self.assertEqual(call().status_code, 409)

    def review(self, **kw):
        data = dict(
            side="LONG",
            entry=99,
            stop=96,
            target=108,
            mode="price",
            desired_rr=2,
            order_type="LIMIT",
            exit_mode="FIXED",
        )
        return self.client.post(
            "/dashboard/preview", headers=self.h, json=dict(data, **kw)
        )

    def confirm_plan(self, ticket, **kw):
        return self.client.post(
            "/dashboard/confirm",
            headers=self.h,
            json=dict({"ticket": ticket, "confirmed": True}, **kw),
        )

    def test_resting_boundary_and_market_recovery_both_sides(self):
        self.login(self.operator)
        for side, sign in [("LONG", 1), ("SHORT", -1)]:
            draft = dict(side=side, stop=100 - sign * 4, target=100 + sign * 8)
            for delta in (0.000001, 0, -0.000001):
                response = self.review(**draft, entry=100 + sign * delta).json()
                self.assertEqual(response["mark"], 100)
                self.assertEqual(response["non_resting"], delta > 0)
                self.assertEqual(bool(response["ticket"]), delta <= 0)
            market = self.review(**draft, entry=100 + sign, order_type="MARKET").json()
            self.assertTrue(market["ticket"])
            self.assertEqual(market["plan"]["entry"], 100)
            self.assertFalse(market["non_resting"])
            self.assertFalse(self.e.events())

    def test_market_fixed_atomic_recovery_and_retry(self):
        self.login(self.operator)
        r = self.review(order_type="MARKET", entry=1).json()
        a = r["plan"]
        self.assertEqual(a["entry"], 100)
        self.assertLessEqual(a["max_risk"], 40)
        self.assertLessEqual(a["quantity"] * a["high"], 1000)
        self.assertEqual(
            self.confirm_plan(r["ticket"], confirmed=False).status_code, 422
        )
        self.assertEqual(self.confirm_plan(r["ticket"], target=1).status_code, 422)
        self.p.state["last_price"] = 100.05
        first = self.confirm_plan(r["ticket"]).json()
        self.assertEqual(first["status"], "FILLED")
        self.assertEqual(self.e.open_position()["entry_price"], 100.05)
        self.assertEqual(self.confirm_plan(r["ticket"]).json()["idempotent"], True)
        self.e.close()
        self.p.start_engine()
        self.e = self.p.engine
        self.assertEqual(self.e.position_plan(self.e.open_position()), a)
        self.e.tick(107, self.t + 1)
        self.assertEqual(self.e.open_position()["current_stop"], 96)
        self.e.tick(110, self.t + 2)
        j = self.client.get("/dashboard/state").json()["journal"][0]
        self.assertEqual(
            (j["exit_reason"], j["exit_price"], j["approved_plan"]),
            ("FIXED_TARGET", 108, a),
        )
        self.assertTrue(self.confirm_plan(r["ticket"]).json()["idempotent"])
        self.assertIsNone(self.review(order_type="MARKET").json()["ticket"])

    def test_short_limit_expiry_restart_fixed_and_gap(self):
        self.login(self.operator)
        cfg = dict(side="SHORT", entry=101, stop=103, target=95, expiry_minutes=5)
        r = self.review(**cfg).json()
        self.assertEqual(self.confirm_plan(r["ticket"]).json()["status"], "PENDING")
        self.e.close()
        self.p.start_engine()
        self.e = self.p.engine
        self.assertEqual(self.e.tick(105, self.t + 300)["expired"], 1)
        for px, reason, exit_px in [(94, "FIXED_TARGET", 95), (106, "STOP", 106)]:
            self.t += 2000
            self.p.state["last_tick_at"] = self.t
            r = self.review(**cfg).json()
            self.confirm_plan(r["ticket"])
            self.e.tick(101, self.t + 1)
            self.e.tick(px, self.t + 2)
            self.assertEqual(
                (
                    self.e.journal()[-1]["exit_reason"],
                    self.e.journal()[-1]["exit_price"],
                ),
                (reason, exit_px),
            )

    def test_bb_long_short_trail_does_not_exit_at_reference(self):
        self.login(self.operator)
        for side, s in [("LONG", 1), ("SHORT", -1)]:
            r = self.review(
                side=side,
                order_type="MARKET",
                exit_mode="BB_TRAIL",
                stop=100 - s * 4,
                target=100 + s,
                mode="ratio",
            ).json()
            self.assertEqual(self.confirm_plan(r["ticket"]).json()["status"], "FILLED")
            p = self.e.open_position()
            initial = p["current_stop"]
            extreme = 100 + s * 10
            self.e.tick(extreme, self.t + 1, 105, 95)
            p = self.e.open_position()
            self.assertEqual(p["trail_stage"], "CROSSED")
            self.assertGreater(s * (p["current_stop"] - initial), 0)
            stop = p["current_stop"]
            self.e.tick(extreme - s * 0.01, self.t + 2)
            self.assertEqual(self.e.open_position()["current_stop"], stop)
            self.assertGreater(
                self.client.get("/dashboard/state").json()["stop_net"], 0
            )
            self.e.tick(stop, self.t + 3)
            self.assertEqual(self.e.journal()[-1]["exit_reason"], "TRAILING_STOP")
            self.t += 2000
            self.p.state["last_tick_at"] = self.t

    def test_confirm_fails_closed_on_stale_drift_or_invalid_session(self):
        self.assertEqual(self.confirm_plan(str(uuid4())).status_code, 401)
        self.login(self.viewer)
        self.assertIsNone(self.review().json()["ticket"])
        self.assertEqual(self.confirm_plan(str(uuid4())).status_code, 403)
        self.login(self.operator)
        r = self.review(order_type="MARKET").json()
        ticket = r["ticket"]
        self.h["origin"] = "https://elsewhere.test"
        self.assertEqual(self.confirm_plan(ticket).status_code, 403)
        self.h["origin"] = "https://desk.test"
        self.p.state["last_price"] = 102
        self.assertEqual(self.confirm_plan(ticket).status_code, 409)
        self.p.state["last_price"] = 100
        self.t += 10
        self.p.state["state"] = "FEED_STALE"
        self.assertEqual(self.confirm_plan(ticket).status_code, 409)
        self.p.state.update(state="RUNNING", last_tick_at=self.t)
        self.t += 21
        self.p.state["last_tick_at"] = self.t
        self.assertEqual(self.confirm_plan(ticket).status_code, 409)
        self.login(self.operator)
        self.assertEqual(self.confirm_plan(ticket).status_code, 409)
        self.assertEqual(self.e.events(), [])

    def test_v12_sizing_both_sides_all_leverages_and_risk_limits(self):
        self.login(self.operator)
        for side, sign in [("LONG", 1), ("SHORT", -1)]:
            for lev in (1, 2, 3):
                for allocation in (5, 100):
                    for stop_dist in (0.5, 8):
                        r = self.review(
                            side=side,
                            order_type="MARKET",
                            stop=100 - sign * stop_dist,
                            target=100 + sign * 5,
                            leverage=lev,
                            allocation_pct=allocation,
                        ).json()
                        a = r["plan"]
                        self.assertTrue(r["ticket"])
                        adverse = a["high"] if sign == 1 else a["low"]
                        unit = abs(adverse - a["stop"]) + a["fee"] * (
                            adverse + a["stop"]
                        )
                        expected = min(
                            a["equity"] * allocation / 100 * lev / a["high"],
                            a["equity"] * 0.04 / unit,
                        )
                        self.assertAlmostEqual(a["quantity"], expected, delta=0.000001)
                        self.assertLessEqual(
                            a["quantity"] * a["high"] / lev, 1000 * allocation / 100
                        )
                        self.assertLessEqual(a["max_risk"], 40)
                r = self.review(
                    side=side,
                    order_type="MARKET",
                    stop=100 - sign * 0.5,
                    target=100 + sign * 5,
                    leverage=lev,
                    allocation_pct=75,
                ).json()
                self.confirm_plan(r["ticket"]).raise_for_status()
                p = self.e.open_position()
                self.assertEqual(self.e.position_plan(p), r["plan"])
                self.e.emergency_close(p["id"], 100, self.t)
                self.t += 1801
                self.p.state["last_tick_at"] = self.t

    def test_v12_private_observations_and_cancel(self):
        for url in ("/dashboard/journal/1/path", "/dashboard/journal/1/path.csv"):
            self.assertEqual(self.client.get(url).status_code, 401)
        url = "/dashboard/orders/1/cancel"
        self.assertEqual(self.client.post(url, headers=self.h).status_code, 401)
        self.login(self.viewer)
        self.assertEqual(self.client.post(url, headers=self.h).status_code, 403)
        self.login(self.operator)
        self.assertEqual(
            self.client.post(
                url, headers={**self.h, "origin": "https://other.test"}
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(url, headers={"origin": self.h["origin"]}).status_code, 403
        )
        self.assertFalse(self.e.events())

    def test_v12_unsafe_and_tampered_terms(self):
        self.login(self.operator)
        for bad in [
            dict(leverage=0),
            dict(leverage=True),
            dict(leverage=4),
            dict(allocation_pct=4),
            dict(allocation_pct=101),
            dict(quantity=123),
        ]:
            self.assertEqual(self.review(**bad).status_code, 422)
        for side, stop, target in [("LONG", 67, 108), ("SHORT", 133, 92)]:
            r = self.review(side=side, entry=100, stop=stop, target=target, leverage=3)
            self.assertEqual(r.status_code, 422)
            self.assertIn("liquidation", r.json()["detail"])
        self.assertFalse(self.e.events())

    def test_v12_activation_band_steps_restart_path_and_csv(self):
        self.login(self.operator)
        for side, s in [("LONG", 1), ("SHORT", -1)]:
            r = self.review(
                side=side,
                order_type="MARKET",
                exit_mode="BB_TRAIL",
                mode="ratio",
                stop=100 - s * 4,
                leverage=3,
            ).json()
            self.confirm_plan(r["ticket"]).raise_for_status()
            p = self.e.open_position()
            oid = p["order_id"]
            pid = p["id"]
            path = f"/dashboard/journal/{pid}/path"
            q = p["quantity"]
            eq = r["plan"]["equity"]
            fee = r["plan"]["fee"]
            self.assertEqual(p["current_stop"], 100 - s * 4)
            band = 100 + s * 2
            for i, (move, trail) in enumerate(
                [(0.99, None), (1, 0.015), (2, 0.0075), (3, 0.0035)]
            ):
                px = 100 + s * move
                self.e.tick(px, self.t + i + 1, band, band)
                p = self.e.open_position()
                self.assertAlmostEqual(
                    p["current_stop"],
                    100 - s * 4 if trail is None else px * (1 - s * trail),
                )
                if i == 1:
                    self.e.close()
                    self.p.start_engine()
                    self.e = self.p.engine
                    self.e.feed_gap(self.t + i + 1, "Repeated gap")
                    self.assertEqual(
                        len(
                            [
                                v
                                for v in self.e.events("FEED_GAP")
                                if v["order_id"] == oid
                            ]
                        ),
                        1,
                    )
            self.assertEqual(
                len(
                    [
                        v
                        for v in self.e.events("TRAIL_ACTIVATED")
                        if v["order_id"] == oid
                    ]
                ),
                1,
            )
            self.assertEqual(self.e.tick(100 + s * 2, self.t + 6)["closed"], 1)
            self.assertIsNotNone(
                self.e.s.one(
                    "select summary from observed_outcomes where position_id=?", (pid,)
                )
            )
            detail = self.client.get(path).json()
            self.assertTrue(detail["gap"])
            self.assertEqual(detail["mfe"]["price"], 100 + s * 3)
            self.assertEqual(detail["mae"]["price"], 100)
            self.assertEqual(detail["mfe"]["ts"], self.t + 4)
            peak = q * (3 - fee * (200 + s * 3))
            self.assertAlmostEqual(detail["mfe"]["net"], peak)
            self.assertAlmostEqual(detail["mfe"]["equity_pct"], peak / eq * 100)
            net = self.e.journal()[-1]["net_pnl"]
            self.assertAlmostEqual(detail["surrender"], peak - net)
            self.assertAlmostEqual(detail["retention_pct"], 100 * net / peak)
            self.assertIn("+03:00", self.client.get(path + ".csv").text)
            self.assertEqual(len(detail["points"]), 6)
            self.assertEqual(self.e.cooldown_until(), self.t + 6 + 1800)
            self.t += 2000
            self.p.state["last_tick_at"] = self.t

    def test_v12_gap_isolated_settlement_and_missing_history(self):
        self.login(self.operator)
        r = self.review(
            order_type="MARKET", stop=99, leverage=3, allocation_pct=10
        ).json()
        self.confirm_plan(r["ticket"]).raise_for_status()
        p = self.e.open_position()
        self.e.tick(1, self.t + 1)
        closed = self.e.journal()[0]
        self.assertEqual(closed["exit_reason"], "PAPER_LIQUIDATION")
        self.assertAlmostEqual(closed["net_pnl"], -p["quantity"] * 100 / 3)
        detail = self.client.get(f"/dashboard/journal/{p['id']}/path").json()
        self.assertIsNone(detail["retention_pct"])
        self.assertIsNone(detail["surrender"])
        self.assertLess(detail["mfe"]["net"], 0)
        # A pre-observation closed row in this disposable fixture, not a fake historical mark.
        old = self.e.s.one(
            "insert into positions(order_id,side,entry_price,quantity,initial_stop,current_stop,best_price,status,opened_ts,closed_ts,net_pnl) values(999,'LONG',1,1,0.9,0.9,1,'CLOSED',1,2,0) returning id"
        )["id"]
        self.e.close()
        self.p.start_engine()
        self.e = self.p.engine
        path = f"/dashboard/journal/{old}/path"
        empty = self.client.get(path).json()
        self.assertIsNone(empty["mae"])
        self.assertIsNone(empty["peak_profit"])
        self.assertFalse(empty["points"])
        self.assertEqual(len(self.client.get(path + ".csv").text.splitlines()), 1)

    def test_v12_version_one_recovery_and_cancel_dedup(self):
        self.login(self.operator)
        a = self.review(order_type="LIMIT", entry=100, exit_mode="BB_TRAIL").json()[
            "plan"
        ]
        a["version"] = 1
        for key in (
            "allocation",
            "leverage",
            "allocation_pct",
            "margin",
            "maintenance",
            "stop_buffer",
            "liquidation",
            "activation_pct",
        ):
            a.pop(key)
        self.e.approve("desk:old-plan", lambda: (a, 100, self.t))
        self.e.close()
        self.p.start_engine()
        self.e = self.p.engine
        self.e.tick(100, self.t + 1)
        p = self.e.open_position()
        self.assertEqual(self.e.position_plan(p), a)
        self.assertAlmostEqual(p["current_stop"], 98.5)
        self.e.emergency_close(p["id"], 100, self.t + 2)
        self.t += 2000
        self.p.state["last_tick_at"] = self.t
        r = self.review(leverage=3).json()
        oid = self.confirm_plan(r["ticket"]).json()["order_id"]
        url = f"/dashboard/orders/{oid}/cancel"
        self.login(self.viewer)
        self.assertEqual(self.client.post(url, headers=self.h).status_code, 403)
        self.login(self.operator)
        for _ in range(2):
            self.assertEqual(
                self.client.post(url, headers=self.h).json()["status"], "CANCELLED"
            )
        self.assertEqual(len(self.e.events("ORDER_CANCELLED")), 1)
        self.assertFalse(self.e.tick(99, self.t + 1)["filled"])

    def test_competing_approvals_and_idempotent_concurrent_receipts(self):
        self.login(self.operator)
        plan = self.review(order_type="MARKET", leverage=3, allocation_pct=80).json()[
            "plan"
        ]
        other = Engine(self.target, self.p.cfg, self.schema)
        callback = lambda: (plan, 100, self.t)
        try:
            with ThreadPoolExecutor(2) as pool:
                results = [
                    pool.submit(e.approve, "desk:race", callback)
                    for e in (self.e, other)
                ]
                self.assertEqual(
                    sorted(f.result()["idempotent"] for f in results), [False, True]
                )
                self.assertEqual(len(self.e.events("ORDER_FILLED")), 1)
            with self.assertRaises(ValueError):
                other.approve("desk:competing", callback)
            self.assertEqual(
                self.e.s.one("select count(*) as n from positions where status='OPEN'")[
                    "n"
                ],
                1,
            )
        finally:
            other.close()

    def test_new_plan_races_strategy_for_single_slot(self):
        self.login(self.operator)
        plan = self.review(order_type="MARKET", leverage=3, allocation_pct=80).json()[
            "plan"
        ]
        other = Engine(self.target, self.p.cfg, self.schema)
        try:
            with ThreadPoolExecutor(2) as pool:
                new = pool.submit(
                    self.e.approve, "desk:race-strategy", lambda: (plan, 100, self.t)
                )
                old = pool.submit(
                    other.submit, "strategy-reversal", "SHORT", 103, 107, self.t
                )
                try:
                    accepted = int(new.result()["status"] == "FILLED")
                except ValueError:
                    accepted = 0
                self.assertEqual(accepted + int(old.result()["status"] == "PENDING"), 1)
                self.assertEqual(
                    int(bool(self.e.open_position()))
                    + int(bool(self.e.pending_order())),
                    1,
                )
        finally:
            other.close()

    def test_roles_origin_and_cookie(self):
        self.assertEqual(self.client.get("/dashboard/state").status_code, 401)
        self.assertEqual(self.order().status_code, 401)
        self.assertEqual(
            self.client.post(
                "/dashboard/positions/1/close", headers=self.h
            ).status_code,
            401,
        )
        self.assertEqual(self.login("incorrect").status_code, 401)
        cookie = self.login(self.viewer).headers["set-cookie"].lower()
        self.assertTrue(
            all(flag in cookie for flag in ["secure", "httponly", "samesite=strict"])
        )
        self.assertEqual(self.client.get("/dashboard/state").json()["role"], "viewer")
        self.assertEqual(self.order().status_code, 403)
        self.login(self.operator)
        self.h["origin"] = "https://other.test"
        self.assertEqual(self.order().status_code, 403)
        self.assertIsNone(self.e.pending_order())
        self.h["origin"] = "https://desk.test"
        self.h.pop("x-sophia-action")
        self.assertEqual(self.order().status_code, 403)
        self.client.post("/dashboard/logout", headers=self.h)
        self.assertEqual(self.client.get("/dashboard/state").status_code, 401)

    def test_disabled_pilot_and_role_rotation_fail_closed(self):
        with patch.dict(os.environ, SOPHIA_PILOT_OPERATOR_TOKEN=self.viewer):
            self.login(self.viewer)
            self.assertEqual(self.order().status_code, 403)
        self.login(self.operator)
        with patch.dict(os.environ, SOPHIA_PILOT_OPERATOR_TOKEN=""):
            self.assertEqual(self.order().status_code, 401)
        self.p.engine = None
        self.assertEqual(self.order().status_code, 503)
        self.assertIsNone(self.e.pending_order())

    def test_closed_candles_chart_and_readiness(self):
        s = chart(self.p.candles)
        self.assertIsNone(s[97]["sma"])
        self.assertEqual(s[98]["sma"], 100)
        self.assertIsNone(s[18]["lower"])
        self.assertEqual(s[19]["upper"], 100)
        self.assertIsNone(s[13]["rsi"])
        self.assertEqual(s[14]["rsi"], 100)
        self.assertIsNone(s[26]["avg"])
        self.assertEqual(s[27]["avg"], 100)
        for candles in [long_setup_candles(), mirror(long_setup_candles())]:
            gates = evaluate(candles, detail=True)
            for side in ["LONG", "SHORT"]:
                self.assertEqual(len(gates["checks"][side]), 7)
                self.assertEqual(
                    all(gates["checks"][side].values()), all(gates[side].values())
                )

    def test_risk_idempotency_exit_and_restart(self):
        self.login(self.operator)
        cid = str(uuid4())
        r = self.order(request_id=cid).json()
        self.assertEqual(r["status"], "PENDING")
        self.assertLessEqual(r["planned_risk"], 40)
        p = self.e.pending_order()
        self.assertEqual(p["expires_ts"] - self.t, 1800)
        self.assertLessEqual(p["quantity"] * 100, 1000)
        self.assertTrue(self.order(request_id=cid).json()["idempotent"])
        self.assertEqual(self.order(request_id=cid, limit_price=99).status_code, 409)
        self.assertEqual(self.order().json()["reason"], "POSITION_OR_PENDING_EXISTS")
        self.e.tick(100, self.t)
        self.e.tick(101, self.t + 1)
        pos = self.e.open_position()
        self.assertEqual(pos["initial_stop"], 96)
        self.assertGreater(pos["current_stop"], pos["initial_stop"])
        self.assertEqual(self.order().json()["reason"], "POSITION_OR_PENDING_EXISTS")
        self.p.state["last_price"] = 101
        path = f"/dashboard/positions/{pos['id']}/close"
        self.assertEqual(
            self.client.post(path, headers=self.h).json()["status"], "CLOSED"
        )
        self.assertTrue(self.client.post(path, headers=self.h).json()["idempotent"])
        self.e.close()
        self.p.start_engine()
        self.e = self.p.engine
        s = self.client.get("/dashboard/state").json()
        self.assertEqual(len(s["journal"]), 1)
        self.assertAlmostEqual(s["equity"], 1000 + s["journal"][0]["net_pnl"])
        self.assertEqual(self.order().json()["reason"], "COOLDOWN")
        self.t += 1800
        self.p.state["last_tick_at"] = self.t
        self.assertEqual(self.order().json()["status"], "PENDING")
        self.e.tick(100, self.t)
        self.client.post(path, headers=self.h)
        self.assertNotEqual(self.e.open_position()["id"], pos["id"])

    def test_reject_unsafe_or_stale_inputs(self):
        self.login(self.operator)
        for kw in [
            {"limit_price": 0},
            {"expiry_minutes": 10},
            {"leverage": 2},
            {"quantity": 1},
            {"stop": 1},
            {"limit_price": "nan"},
            {"limit_price": "inf"},
        ]:
            self.assertEqual(self.order(**kw).status_code, 422)
        for side, price in [("LONG", 101), ("SHORT", 99)]:
            self.assertEqual(self.order(side=side, limit_price=price).status_code, 409)
        self.t += 60
        self.assertEqual(self.order().status_code, 409)
        self.assertIsNone(self.e.pending_order())

    def test_all_expiries(self):
        self.login(self.operator)
        for expiry in [5, 15, 30, 60, 90]:
            self.p.candles[-1]["open_ts"] = self.t - FOUR_H
            self.p.state["last_tick_at"] = self.t
            self.assertEqual(
                self.order(expiry_minutes=expiry).json()["status"], "PENDING"
            )
            self.t += expiry * 60
            self.assertEqual(self.e.tick(100, self.t)["expired"], 1)
            self.assertIsNone(self.e.open_position())

    def test_pre_submission_feed_extrema_do_not_fill_new_limit(self):
        self.login(self.operator)
        f = self.p.feed = FeedCore(clock=lambda: self.t)
        f.connected = True
        for tid, px in enumerate([80, 100]):
            f.on_message({"e": "trade", "p": px, "t": tid})
        self.assertEqual(self.order(limit_price=90).json()["status"], "PENDING")
        self.assertEqual(f.drain()[0], [100])

    def test_independent_writers_share_single_slot(self):
        other = Engine(self.target, self.p.cfg, self.schema)
        try:
            with ThreadPoolExecutor(2) as pool:
                futures = [
                    pool.submit(e.submit, str(uuid4()), "LONG", 100, 96, self.t)
                    for e in (self.e, other)
                ]
                self.assertEqual(
                    sorted(f.result()["status"] for f in futures),
                    ["PENDING", "REJECTED"],
                )
                ticks = [pool.submit(e.tick, 100, self.t) for e in (self.e, other)]
                self.assertEqual(sum(f.result()["filled"] for f in ticks), 1)
        finally:
            other.close()


if os.getenv("TEST_PG_URL"):

    class PostgresConsole(Console):
        backend = "pg"
