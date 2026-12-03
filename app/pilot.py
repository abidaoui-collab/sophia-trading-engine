"""Paper pilot runtime: public Binance data in, paper orders out. Never talks to an exchange account."""
import json
import os
import threading
import time
import urllib.request

from .engine import Engine, Config
from .feed import FeedCore, WsRunner, WS_URL
from .strategy import on_closed_4h, bands

SYMBOL = "ETHUSDT"
BASE = os.getenv("SOPHIA_MARKET_DATA_URL", "https://data-api.binance.vision")
FOUR_H = 4 * 3600
BAND_GRACE = 600          # seconds allowed to fetch a newly closed 4H candle before the band reference is stale


def _get(path):
    with urllib.request.urlopen(urllib.request.Request(BASE + path, headers={"User-Agent": "sophia-paper-pilot"}), timeout=10) as r:
        return json.loads(r.read())


def fetch_price(symbol=SYMBOL):
    p = float(_get(f"/api/v3/ticker/price?symbol={symbol}")["price"])
    if not p > 0:
        raise ValueError("bad price")
    return p


def fetch_closed_4h(symbol=SYMBOL, limit=120, now_ms=None):
    now_ms = now_ms or int(time.time() * 1000)
    rows = _get(f"/api/v3/klines?symbol={symbol}&interval=4h&limit={limit}")
    return [{"open_ts": r[0] / 1000, "open": float(r[1]), "high": float(r[2]), "low": float(r[3]), "close": float(r[4])}
            for r in rows if r[6] < now_ms]          # closeTime in the past => candle is closed


class Pilot:
    def __init__(self, target, schema, interval=None, cfg=None, price_fn=fetch_price, candles_fn=fetch_closed_4h,
                 clock=time.time, feed=None):
        self.lock = threading.RLock()  # serialize monitor, snapshots and console on this connection
        self.feed = feed                     # FeedCore (ws mode) or None (REST-poll mode, used by legacy tests)
        self.runner = None
        self.candles = None
        self.candles_at = 0.0
        self.target, self.schema = target, schema
        self.interval = interval if interval is not None else (5 if feed else 15)
        self.cfg = cfg or Config(cooldown_seconds=30 * 60, expiry_minutes=int(os.getenv('SOPHIA_PENDING_EXPIRY_MINUTES', '30')))
        self.price_fn, self.candles_fn, self.clock = price_fn, candles_fn, clock
        self.engine = None
        self.state = {"state": "STARTING", "last_tick_at": None, "last_price": None, "error": None,
                      "ticks": 0, "recovered": None, "data_source": WS_URL if feed else BASE,
                      "feed_mode": "ws" if feed else "rest"}
        self._stop = threading.Event()

    def start_engine(self):
        self.engine = Engine(self.target, self.cfg, self.schema)
        pos, pend = self.engine.open_position(), self.engine.pending_order()
        if pos or pend:
            self.engine.feed_gap(self.clock(), 'Pilot resumed; continuity not verified')
        self.state["recovered"] = {"open_position": bool(pos), "pending_order": bool(pend),
                                   "closed_trades": len(self.engine.journal())}

    def _band_reference(self, now):
        """Last COMPLETED 4H candles. Refetched only when a newer candle should exist; stale => None (fail closed)."""
        c = self.candles
        due = c is None or now >= c[-1]["open_ts"] + 2 * FOUR_H
        if due and now - self.candles_at >= 20:       # throttle refetch attempts
            self.candles_at = now
            try:
                fresh = self.candles_fn()
                if fresh:
                    self.candles = c = fresh
            except Exception as exc:
                self.state["band_error"] = f"{type(exc).__name__}: {str(exc)[:100]}"
        if c is None or now > c[-1]["open_ts"] + 2 * FOUR_H + BAND_GRACE:
            return None
        return c

    def step(self):
        with self.lock:
            return self._step()

    def _step(self):
        if self.engine is None:
            self.start_engine()
        now = self.clock()
        candles = self._band_reference(now)
        if candles is None:
            self.state.update(state="BAND_REFERENCE_STALE", error="no current completed 4H candle data; not acting")
            self.engine.feed_gap(now, 'Completed band unavailable')
            self._log_state("BAND_REFERENCE_STALE")
            return None
        if self.feed:
            prices, status = self.feed.drain()
            previous = self.state.get('feed') or {}
            self.state["feed"] = self.feed.snapshot()
            if any(self.state['feed'].get(k,0) > previous.get(k,0) for k in ('disconnects','compressed','silences')):
                self.engine.feed_gap(now, 'Stream interrupted or path compressed')
            if status != "OK":
                self.state.update(state="FEED_" + status, error="price feed not fresh; not acting (fail closed)")
                self.engine.feed_gap(now, 'Feed '+status)
                self._log_state("FEED_" + status)
                return None
        else:
            prices = [self.price_fn()]
        closes = [c["close"] for c in candles]
        up, _, lo = bands(closes)
        last = candles[-1]["open_ts"]
        if self.engine.entries_enabled and str(last) != self.engine.get_meta("last_candle_eval"):   # once per closed 4H candle, survives restarts
            res = on_closed_4h(self.engine, SYMBOL, candles, now)
            self.engine.set_meta("last_candle_eval", last)
            self.state["last_signal"] = res
        total = {"expired": 0, "filled": 0, "closed": 0, "stop_moved": 0}
        for price in prices:        # ordered local extremes since the last tick: intrabar crossings are not missed
            out = self.engine.tick(price, now, up, lo)
            for k in total:
                total[k] += out[k]
        price = prices[-1]
        self.engine.set_meta("heartbeat", now)
        self.state.update(state="RUNNING", last_tick_at=now, last_price=price, error=None,
                          ticks=self.state["ticks"] + 1, last_tick=total, bb_upper=up, bb_lower=lo,
                          bb_ref_candle_open=last, path_points=len(prices))
        if self.state["ticks"] % 6 == 1 or any(total.values()):
            print(json.dumps({'message': f'PILOT_TICK price={price} points={len(prices)} {total}', 'event': 'PILOT_TICK',
                              'price': price, 'out': total, 'bb': [round(lo, 2), round(up, 2)], 'feed': self.state.get("feed"),
                              'recovered': self.state['recovered']}, default=str), flush=True)
        return total

    def _log_state(self, kind):
        n = self.state.get("_n_" + kind, 0) + 1
        self.state["_n_" + kind] = n
        if n % 12 == 1:                   # rate-limited
            print(json.dumps({'message': f'PILOT_{kind} {self.state.get("feed")}', 'level': 'error', 'event': kind}, default=str), flush=True)

    def run(self):
        if self.feed and self.runner is None:
            self.runner = WsRunner(self.feed)
            threading.Thread(target=self.runner.run, daemon=True, name='binance-ws').start()
        while not self._stop.is_set():
            try:
                self.step()
            except Exception as exc:                      # fail closed: keep API up, retry, never trade blind
                print(json.dumps({'message': f'PILOT_ERROR {type(exc).__name__}', 'level': 'error', 'event': 'PILOT_ERROR'}), flush=True)
                with self.lock:
                    self.state.update(state="DEGRADED", error=type(exc).__name__)
                    try:
                        if self.engine:
                            self.engine.close()
                    finally:
                        self.engine = None
            self._stop.wait(self.interval)

    def stop(self):
        self._stop.set()
        if self.runner:
            self.runner.stop()

    def snapshot(self):
        with self.lock:
            return self._snapshot()

    def _snapshot(self):
        e = self.engine
        snap = dict(self.state)
        if e:
            try:
                snap.update(equity=e.equity(), open_position=e.open_position(), pending_order=e.pending_order(),
                            journal=e.journal()[-20:])
            except Exception as exc:
                snap["snapshot_error"] = type(exc).__name__
        return snap
