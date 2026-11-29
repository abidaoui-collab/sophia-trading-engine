"""Phase 3.1: WebSocket feed, reconnect/backoff, stale fail-closed, duplicates, intrabar crossings."""
import json, os, tempfile, unittest
from app.engine import Engine, Config
from app.feed import FeedCore, WsRunner, MAX_PATH
from app.pilot import Pilot
from app.acceptance import T0, long_setup_candles


def trade(tid, price):
    return json.dumps({"e": "trade", "t": tid, "p": f"{price:.8f}", "s": "ETHUSDT"})


class Clock:
    def __init__(self, t=T0 + 62 * 14400 + 5): self.t = t
    def __call__(self): return self.t


class FakeConn:
    """Scripted connection: items are raw messages, 'TIMEOUT', or an Exception instance to raise."""
    def __init__(self, items, clock=None, tick=0.0):
        self.items, self.closed, self.clock, self.tick = list(items), False, clock, tick
    def recv(self, timeout=None):
        if not self.items: raise ConnectionError("closed by peer")
        it = self.items.pop(0)
        if self.clock: self.clock.t += self.tick
        if it == "TIMEOUT": raise TimeoutError()
        if isinstance(it, Exception): raise it
        return it
    def close(self): self.closed = True


class FeedCoreTests(unittest.TestCase):
    def test_duplicates_and_invalid_dropped(self):
        clk = Clock(); f = FeedCore(clock=clk)
        self.assertTrue(f.on_message(trade(1, 100.0)))
        self.assertFalse(f.on_message(trade(1, 100.0)))              # duplicate id
        self.assertFalse(f.on_message(trade(1, 150.0)))              # duplicate id with different price: ignored
        for bad in ("not json", json.dumps({"e": "kline"}), trade(2, -1.0), json.dumps({"e": "trade", "t": 3, "p": "nan"})):
            self.assertFalse(f.on_message(bad))
        self.assertTrue(f.on_message(trade(2, 101.0)))
        prices, status = f.drain()
        self.assertEqual((prices, status), ([100.0, 101.0], "OK"))
        s = f.snapshot(); self.assertEqual((s["messages"], s["duplicates"], s["invalid"]), (2, 2, 4))

    def test_path_keeps_ordered_extremes(self):
        f = FeedCore(clock=Clock())
        for i, p in enumerate([100, 101, 103, 110.5, 109, 107, 105, 106, 105.5]): f.on_message(trade(i, p))
        prices, _ = f.drain()
        self.assertEqual(prices, [100, 110.5, 105, 106, 105.5])      # up-leg top, down-leg bottom, turning points kept
        self.assertEqual(f.drain(), ([105.5], "OK"))                 # nothing new: last known price, still fresh

    def test_path_bounded(self):
        f = FeedCore(clock=Clock())
        for i in range(5 * MAX_PATH):
            f.on_message(trade(i, 100 + (i % 2) * (1 + i / 1e5)))   # zigzag noise
        f.on_message(trade(10 ** 7, 120.0)); f.on_message(trade(10 ** 7 + 1, 90.0)); f.on_message(trade(10 ** 7 + 2, 100.0))
        prices, _ = f.drain()
        self.assertLessEqual(len(prices), MAX_PATH + 4)
        self.assertIn(120.0, prices); self.assertIn(90.0, prices)    # global extremes survive compression
        self.assertLess(prices.index(120.0), prices.index(90.0))

    def test_stale_and_no_data(self):
        clk = Clock(); f = FeedCore(stale_after=15, clock=clk)
        self.assertEqual(f.drain(), ([], "NO_DATA"))
        f.on_message(trade(1, 100.0)); clk.t += 15
        self.assertEqual(f.drain()[1], "OK")                         # exactly at limit: fresh
        clk.t += 0.01
        self.assertEqual(f.drain(), ([], "STALE"))
        f.on_message(trade(2, 100.5))
        self.assertEqual(f.drain()[1], "OK")


class RunnerTests(unittest.TestCase):
    def test_reconnect_with_backoff_and_reset(self):
        clk = Clock(); f = FeedCore(clock=clk); sleeps = []
        conns = [FakeConn([trade(1, 100.0), trade(2, 100.1), ConnectionError("reset")], clk),     # healthy then drops
                 OSError("dns"), OSError("refused"), OSError("refused"),                           # 3 failed connects
                 FakeConn([trade(3, 100.2), "TIMEOUT", trade(4, 100.3)], clk)]                     # recovers
        def connector(url):
            c = conns.pop(0)
            if isinstance(c, Exception): raise c
            return c
        r = WsRunner(f, connector=connector, sleep=sleeps.append, clock=clk)
        r.run(max_connects=5)
        # drop after a healthy connection waits 1s; consecutive connect failures double; the recovered connection resets to 1s
        self.assertEqual(r.delays, [1.0, 2.0, 4.0, 8.0, 1.0])
        s = f.snapshot()
        self.assertEqual((s["messages"], s["connect_errors"], s["reconnects"], s["disconnects"]), (4, 3, 1, 2))
        self.assertEqual(f.last_price, 100.3)

    def test_backoff_capped_at_30(self):
        f = FeedCore(clock=Clock()); n = [0]
        def connector(url): n[0] += 1; raise OSError("down")
        r = WsRunner(f, connector=connector, sleep=lambda s: None)
        r.run(max_connects=9)
        self.assertEqual(r.delays, [1, 2, 4, 8, 16, 30, 30, 30, 30])

    def test_silent_connection_forces_reconnect(self):
        clk = Clock(); f = FeedCore(clock=clk)
        c1 = FakeConn([trade(1, 100.0)] + ["TIMEOUT"] * 5, clk, tick=10.0)   # 5 x 10s silence > 30s limit
        c2 = FakeConn([trade(2, 100.5)], clk)
        conns = [c1, c2]
        r = WsRunner(f, connector=lambda u: conns.pop(0), sleep=lambda s: None, clock=clk)
        r.run(max_connects=2)
        self.assertTrue(c1.closed); self.assertEqual(f.snapshot()["reconnects"], 1); self.assertEqual(f.last_price, 100.5)


class PilotFeedTests(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "f.db")
        self.clk = Clock()
        self.cs = long_setup_candles()
        self.feed = FeedCore(stale_after=15, clock=self.clk)
        self.p = Pilot(self.path, "x", feed=self.feed, candles_fn=lambda: self.cs, clock=self.clk, cfg=Config())
        self.p.start_engine(); self.eng = self.p.engine
        self.eng.set_meta("last_candle_eval", self.cs[-1]["open_ts"])      # no strategy signal in these tests
        from app.strategy import bands
        up, _, lo = bands([c["close"] for c in self.cs]); self.up, self.lo = up, lo
        self.tid = 0
    def feed_prices(self, *ps):
        for x in ps:
            self.tid += 1; self.feed.on_message(trade(self.tid, x))
    def open_long(self, entry):
        self.eng.submit("L", "LONG", entry, entry * 0.96, self.clk.t)
        self.feed_prices(entry); self.p.step()
        self.assertIsNotNone(self.eng.open_position())
    def tearDown(self): self.p.engine and self.p.engine.close()

    def test_bb_reference_is_last_completed_4h(self):
        self.feed.on_message(trade(1, 1500.0)); self.p.step()
        self.assertAlmostEqual(self.p.state["bb_upper"], self.up); self.assertAlmostEqual(self.p.state["bb_lower"], self.lo)
        self.assertEqual(self.p.state["bb_ref_candle_open"], self.cs[-1]["open_ts"])

    def test_missed_crossing_detected_via_path_vs_rest_control(self):
        entry = round(self.up * 0.97, 2)
        self.open_long(entry)
        self.clk.t += 5
        # between two monitor ticks the market spikes through the band and falls back; only the last price is inside
        self.feed_prices(entry * 1.01, self.up * 1.002, self.up * 0.9995, self.up * 0.999)
        self.p.step()
        pos = self.eng.open_position()
        self.assertEqual(pos["trail_stage"], "CROSSED")
        self.assertAlmostEqual(pos["best_price"], self.up * 1.002)
        self.assertAlmostEqual(pos["current_stop"], self.up * 1.002 * 0.9965)
        # control: REST-style single last price at the same moment sees no touch, no cross
        e2 = Engine(os.path.join(tempfile.mkdtemp(), "c.db"), Config(), "x")
        e2.submit("L", "LONG", entry, entry * 0.96, T0); e2.tick(entry, T0, self.up, self.lo)
        e2.tick(self.up * 0.999, T0 + 5, self.up, self.lo)
        self.assertEqual(e2.open_position()["trail_stage"], "NONE"); e2.close()

    def test_short_missed_crossing_below_lower_band(self):
        entry = round(self.lo * 1.03, 2)
        self.eng.submit("S", "SHORT", entry, entry * 1.04, self.clk.t); self.feed_prices(entry); self.p.step()
        self.clk.t += 5
        self.feed_prices(entry * 0.99, self.lo * 0.998, self.lo * 1.0005, self.lo * 1.001)
        self.p.step()
        pos = self.eng.open_position()
        self.assertEqual(pos["trail_stage"], "CROSSED")
        self.assertAlmostEqual(pos["current_stop"], self.lo * 0.998 * 1.0035)

    def test_duplicate_events_do_not_change_outcome(self):
        entry = round(self.up * 0.97, 2); self.open_long(entry); self.clk.t += 5
        for _ in range(3):
            self.feed.on_message(trade(900, self.up * 1.002))        # same trade id replayed (reconnect overlap)
        self.p.step()
        self.assertEqual(self.feed.snapshot()["duplicates"], 2)
        self.assertEqual(self.eng.open_position()["trail_stage"], "CROSSED")
        self.assertEqual(len(self.eng.events("TRAIL_STAGE")), 1)

    def test_stale_feed_fails_closed_no_fill_no_exit(self):
        self.eng.submit("L", "LONG", 1500.0, 1440.0, self.clk.t)     # pending limit
        self.feed_prices(1550.0); self.p.step()
        self.clk.t += 16                                              # feed silent > 15s; last price stays 1550
        self.assertIsNone(self.p.step()); self.assertEqual(self.p.state["state"], "FEED_STALE")
        self.assertIsNone(self.eng.open_position())
        # a stale quote at the limit must not fill: simulate price recorded long ago at/below limit
        self.feed_prices(1499.0); self.clk.t += 16
        self.assertIsNone(self.p.step()); self.assertIsNone(self.eng.open_position())
        self.assertEqual(self.p.state["state"], "FEED_STALE")
        self.feed_prices(1498.0); self.clk.t += 1                     # reconnected, fresh again
        self.p.step(); self.assertEqual(self.p.state["state"], "RUNNING")
        self.assertIsNotNone(self.eng.open_position())               # fills only on fresh data

    def test_stale_open_position_not_stopped_on_stale_price(self):
        entry = round(self.up * 0.97, 2); self.open_long(entry)
        stop = self.eng.open_position()["current_stop"]
        self.feed_prices(stop * 0.9); self.clk.t += 20               # a crash tick, then silence
        self.assertIsNone(self.p.step())
        self.assertIsNotNone(self.eng.open_position())               # not acted on stale: no silent exit decision

    def test_no_data_at_start_fails_closed(self):
        self.assertIsNone(self.p.step()); self.assertEqual(self.p.state["state"], "FEED_NO_DATA")

    def test_band_reference_stale_fails_closed(self):
        self.feed_prices(1500.0); self.p.step(); self.assertEqual(self.p.state["state"], "RUNNING")
        self.p.candles_fn = lambda: (_ for _ in ()).throw(OSError("klines down"))
        self.clk.t = self.cs[-1]["open_ts"] + 2 * 14400 + 100        # a newer 4H candle is closed but unfetched
        self.feed_prices(1501.0); self.assertIsNotNone(self.p.step())  # within the 10 min grace the previous reference is still current
        self.clk.t = self.cs[-1]["open_ts"] + 2 * 14400 + 601
        self.feed_prices(1502.0); self.p.candles_at = 0
        self.assertIsNone(self.p.step()); self.assertEqual(self.p.state["state"], "BAND_REFERENCE_STALE")

    def test_engine_semantics_unchanged_single_price_matches_rest_mode(self):
        entry = round(self.up * 0.97, 2); self.open_long(entry); self.clk.t += 5
        self.feed_prices(self.up * 0.98); self.p.step()
        pos = self.eng.open_position()
        self.assertEqual(pos["trail_stage"], "NONE")
        self.assertAlmostEqual(pos["current_stop"], self.up * 0.98 * 0.985)


if __name__ == "__main__":
    unittest.main(verbosity=2)
