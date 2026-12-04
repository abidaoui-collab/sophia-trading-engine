"""Archived contract prices and isolated ledgers only; no network required."""

import csv
import os
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

from app import futures as f
from app.alignment import AlignedPilot
from app.dashboard import chart, quote
from app.engine import Engine
from tests import test_dashboard


def archive():
    with (
        Path(__file__).with_name("fixtures").joinpath("ethusdt-um-4h.csv").open() as src
    ):
        return [[int(r[0]), *r[1:6], int(r[6])] for r in csv.reader(src)]


def push(feed, now, kind, **values):
    stream = {
        "aggTrade": "aggTrade",
        "markPriceUpdate": "markPrice@1s",
        "kline": "kline_4h",
    }[kind]
    return feed.on_message(
        dict(
            stream="ethusdt@" + stream,
            data=dict({"s": "ETHUSDT", "E": int(now * 1000), "e": kind}, **values),
        )
    )


def prices(feed, now, last=2282.0, mark=2283.0, candle=2282.0, seq=1):
    t = int(now // f.PERIOD) * f.PERIOD * 1000
    assert push(
        feed,
        now,
        "kline",
        k=dict(
            t=t,
            T=t + 14400000 - 1,
            o="2322.35",
            h=max(2323.74, candle),
            l=min(2261.88, candle),
            c=candle,
            s="ETHUSDT",
            i="4h",
            x=False,
        ),
    )
    assert push(feed, now, "markPriceUpdate", p=mark)
    assert push(feed, now, "aggTrade", p=last, a=seq, T=int(now * 1000))


class Data(unittest.TestCase):
    def test_checked_archive_and_independent_decimal_reference(self):
        rows = archive()
        end = rows[-1][6] / 1000 + 0.001
        bars = f.history(rows, end)
        self.assertEqual(len(bars), 500)
        series = chart(bars)
        b = series[-1]
        self.assertEqual(
            [b[k] for k in ("open_ts", "open", "high", "low", "close")],
            [1706731200, 2322.35, 2323.74, 2261.88, 2282.0],
        )
        for k, v in [
            ("rsi", 45.36517498204306),
            ("avg", 59.14041491023911),
            ("sma", 2367.8252525252525),
        ]:
            self.assertAlmostEqual(b[k], v, places=8)
        for k, i in [("rsi", 14), ("avg", 27), ("middle", 19), ("sma", 98)]:
            self.assertTrue(all(r[k] is None for r in series[:i]))
            self.assertIsNotNone(series[i][k])
        for bad in (rows[:-1], rows[:100] + rows[101:], rows + [rows[-1]], rows[-99:]):
            with self.assertRaises(ValueError):
                f.history(bad, end)

    def test_archive_forming_at_2039_without_future_minutes(self):
        rows = archive()
        asof = 1706733540
        with (
            Path(__file__)
            .with_name("fixtures")
            .joinpath("ethusdt-um-2039.csv")
            .open() as src
        ):
            minutes = list(csv.reader(src))
        self.assertEqual(int(minutes[-1][6]), asof * 1000 - 1)
        forming = f.bar(
            rows[-1][0],
            rows[-1][6],
            minutes[0][1],
            max(float(r[2]) for r in minutes),
            min(float(r[3]) for r in minutes),
            minutes[-1][4],
        )
        b = chart(f.history(rows, asof) + [forming])[-1]
        self.assertEqual(
            [b[k] for k in ("open", "high", "low", "close")],
            [2322.35, 2323.74, 2294, 2300.83],
        )
        self.assertAlmostEqual(b["rsi"], 49.15418943334639)
        self.assertAlmostEqual(b["avg"], 59.41105879961792)

    def test_separate_streams_out_of_order_stale_and_reconnect(self):
        now = [1706731230]
        feed = f.ContractFeed(clock=lambda: now[0])
        feed.connected = True
        prices(feed, now[0])
        self.assertTrue(feed.ready(now[0]))
        self.assertNotEqual(feed.mark, feed.last_price)
        self.assertFalse(push(feed, now[0], "aggTrade", a=1, p=1, T=now[0] * 1000))
        self.assertFalse(push(feed, now[0] - 1, "markPriceUpdate", p=1))
        self.assertFalse(push(feed, now[0], "markPriceUpdate", s="BTCUSDT", p=1))
        self.assertFalse(push(feed, now[0], "markPriceUpdate", p="nan"))
        now[0] += 16
        self.assertTrue(feed.snapshot()["stale"])
        self.assertFalse(push(feed, now[0] - 16, "markPriceUpdate", p=1))
        gen = feed.generation
        feed.connected = False
        feed.connected = True
        self.assertGreater(feed.generation, gen)
        self.assertFalse(feed.events)
        self.assertIsNone(feed.forming)
        push(feed, now[0], "markPriceUpdate", p=1)
        self.assertFalse(feed.ready(now[0]))


class Book(unittest.TestCase):
    backend = "sqlite"

    def setUp(self):
        c = self.c = test_dashboard.Console()
        c.backend = self.backend
        c.setUp()
        self.addCleanup(c.doCleanups)
        self.addCleanup(c.tearDown)
        self.rows = archive()
        self.now = self.rows[-1][0] / 1000 + 2348
        self.p = AlignedPilot(
            c.target,
            c.schema,
            clock=lambda: self.now,
            rows=lambda: self.rows,
            runner=Mock(),
        )
        self.p.engine = c.e
        c.p = self.p
        self.e = c.e
        c.login(c.operator)

    def start(self):
        self.p.step()
        feed = self.p.feed
        feed.connected = True
        prices(feed, self.now)
        self.p.step()
        self.assertEqual(self.p.state["state"], "RUNNING")
        self.assertEqual(self.e.instrument, f.PERP)

    def test_public_restriction_no_fallback_or_ledger_writes(self):
        self.p.rows = Mock(
            side_effect=urllib.error.HTTPError("url", 451, "restricted", {}, None)
        )
        self.p.step()
        self.p.step()
        self.p.rows.assert_called_once()
        self.assertIn("451", self.p.state["migration"])
        self.assertIsNone(self.p.runner)
        self.assertFalse(self.e.events())
        self.assertIsNone(self.e.get_meta("instrument"))
        self.assertIsNone(quote(self.p, self.now))

    def test_defer_legacy_fill_close_cutover_restart_and_old_writer(self):
        e = self.e
        e.submit("old", "LONG", 100, 96, self.now)
        # A pre-V12.2 row has no instrument. Do not rewrite its plan or signal.
        e.s.x("update orders set signal=null where client_request_id='old'")
        old = Engine(self.c.target, schema=self.c.schema)
        self.addCleanup(old.close)
        self.p.candles_fn = lambda: chart(f.history(self.rows, self.now))
        self.p.step()
        self.assertEqual(self.p.source, f.SPOT)
        self.assertFalse(e.activate_futures())
        self.assertFalse(e.entries_enabled)
        e.tick(100, self.now)
        self.p.step()
        self.assertEqual(self.p.source, f.SPOT)
        e.emergency_close(e.open_position()["id"], 100, self.now)
        ledger = e.journal()
        self.start()
        self.assertEqual(ledger, e.journal())
        self.assertEqual(ledger[-1]["instrument"], f.SPOT)
        self.assertIsNone(
            e.s.one("select signal from orders where client_request_id='old'")["signal"]
        )
        self.assertGreater(e.cooldown_until(), self.now)
        with self.assertRaises(ValueError):
            old.submit("stale", "LONG", 100, 96, self.now)
        with self.assertRaises(ValueError):
            old.tick(100, self.now)
        self.p.engine = None
        self.p.step()
        self.addCleanup(self.p.engine.close)
        self.assertEqual(self.p.engine.instrument, f.PERP)

    def test_provisional_never_signals_or_changes_execution_bands_rollover_once(self):
        with patch("app.alignment.on_closed_4h", return_value=None) as auto:
            self.start()
            closed = list(self.p.candles)
            auto.assert_called_once_with(self.e, f.PERP, closed, self.now)
            feed = self.p.feed
            self.now += 1
            prices(feed, self.now, candle=2450, seq=2)
            self.p.step()
            state = self.c.client.get("/dashboard/state").json()
            self.assertEqual(state["forming"]["close"], 2450)
            self.assertNotEqual(state["forming"]["upper"], state["series"][-1]["upper"])
            self.assertEqual(len(state["provisional_gates"]["LONG"]), 7)
            self.assertEqual(self.p.candles, closed)
            self.assertEqual(self.p.state["bb_upper"], state["series"][-1]["upper"])
            auto.assert_called_once()
            self.now = self.rows[-1][6] / 1000 + 0.001
            self.p.step()
            self.assertIsNone(quote(self.p, self.now))
            auto.assert_called_once()
            prices(feed, self.now)
            self.p.step()
            self.p.step()
            self.assertEqual(auto.call_count, 2)
            self.assertEqual(self.p.candles[-1]["close"], 2282)
            self.assertEqual(self.e.get_meta("last_futures_candle_eval"), "1706731200")
            self.assertFalse(self.e.events())

    def preview(self):
        res = self.c.client.post(
            "/dashboard/preview",
            headers=self.c.h,
            json=dict(
                side="LONG",
                entry=2282,
                stop=2270,
                order_type="MARKET",
                mode="ratio",
                desired_rr=2,
                leverage=3,
            ),
        )
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()

    def confirm(self, ticket):
        return self.c.client.post(
            "/dashboard/confirm",
            headers=self.c.h,
            json=dict(confirmed=True, ticket=ticket),
        )

    def test_rollover_preserves_observed_stop_and_uses_prior_confirmed_bands(self):
        self.now = self.rows[-1][6] / 1000 - 1
        self.start()
        r = self.preview()
        self.assertEqual(self.confirm(r["ticket"]).status_code, 200)
        previous = self.p.state["bb_upper"]
        self.now += 0.5
        push(self.p.feed, self.now, "aggTrade", a=2, p=2269, T=int(self.now * 1000))
        self.now += 2
        prices(self.p.feed, self.now, seq=3)
        with patch.object(self.e, "tick", wraps=self.e.tick) as tick:
            self.p.step()
            self.assertEqual(tick.call_args_list[0].args[2], previous)
        self.assertEqual(self.e.journal()[-1]["exit_reason"], "STOP")
        self.assertEqual(self.e.journal()[-1]["exit_price"], 2269)

    def test_unhealthy_exchange_mark_blocks_review_and_confirmation(self):
        self.start()
        good = self.preview()
        push(self.p.feed, self.now, "markPriceUpdate", p=1490)
        self.assertIsNone(self.preview()["ticket"])
        self.assertEqual(self.confirm(good["ticket"]).status_code, 409)
        self.assertFalse(self.e.events())

    def test_manual_trade_separate_mark_liquidation_and_ticket_fence(self):
        self.start()
        feed = self.p.feed
        r = self.preview()
        self.assertEqual(r["plan"]["instrument"], f.PERP)
        feed.connected = False
        feed.connected = True
        prices(feed, self.now)
        self.p.step()
        self.assertEqual(self.confirm(r["ticket"]).status_code, 409)
        r = self.preview()
        self.assertEqual(self.confirm(r["ticket"]).status_code, 200)
        self.assertEqual(self.e.open_position()["entry_price"], 2282)
        self.assertEqual(self.e.trade_instrument(self.e.open_position()), f.PERP)
        self.now += 1
        push(feed, self.now, "markPriceUpdate", p=2260)
        self.p.step()
        self.assertIsNotNone(
            self.e.open_position()
        )  # mark below stop, no contract stop
        self.now += 1
        push(feed, self.now, "markPriceUpdate", p=1490)
        self.p.step()
        trade = self.e.journal()[-1]
        self.assertEqual(
            (trade["exit_price"], trade["exit_reason"]), (1490, "PAPER_LIQUIDATION")
        )
        self.assertEqual(trade["instrument"], f.PERP)


@unittest.skipUnless(os.getenv("TEST_PG_URL"), "disposable Postgres not configured")
class PgBook(Book):
    backend = "pg"
