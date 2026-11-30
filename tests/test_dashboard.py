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
            ["Entry is not a resting limit"],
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
