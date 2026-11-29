"""Paper pilot runtime: public Binance data in, paper orders out. Never talks to an exchange account."""
import json
import os
import threading
import time
import urllib.request

from .engine import Engine, Config
from .strategy import on_closed_4h, bands

SYMBOL = "ETHUSDT"
BASE = os.getenv("SOPHIA_MARKET_DATA_URL", "https://data-api.binance.vision")
FOUR_H = 4 * 3600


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
    def __init__(self, target, schema, interval=15, cfg=None, price_fn=fetch_price, candles_fn=fetch_closed_4h, clock=time.time):
        self.target, self.schema, self.interval = target, schema, interval
        self.cfg = cfg or Config(expiry_minutes=int(os.getenv('SOPHIA_PENDING_EXPIRY_MINUTES', '30')))
        self.price_fn, self.candles_fn, self.clock = price_fn, candles_fn, clock
        self.engine = None
        self.state = {"state": "STARTING", "last_tick_at": None, "last_price": None, "error": None,
                      "ticks": 0, "recovered": None, "data_source": BASE}
        self._stop = threading.Event()

    def start_engine(self):
        self.engine = Engine(self.target, self.cfg, self.schema)
        pos, pend = self.engine.open_position(), self.engine.pending_order()
        self.state["recovered"] = {"open_position": bool(pos), "pending_order": bool(pend),
                                   "closed_trades": len(self.engine.journal())}

    def step(self):
        if self.engine is None:
            self.start_engine()
        price, candles, now = self.price_fn(), self.candles_fn(), self.clock()
        closes = [c["close"] for c in candles]
        up, _, lo = bands(closes)
        last = candles[-1]["open_ts"]
        if str(last) != self.engine.get_meta("last_candle_eval"):   # once per closed 4H candle, survives restarts
            res = on_closed_4h(self.engine, SYMBOL, candles, now)
            self.engine.set_meta("last_candle_eval", last)
            self.state["last_signal"] = res
        out = self.engine.tick(price, now, up, lo)
        self.engine.set_meta("heartbeat", now)
        self.state.update(state="RUNNING", last_tick_at=now, last_price=price, error=None,
                          ticks=self.state["ticks"] + 1, last_tick=out, bb_upper=up, bb_lower=lo)
        print(json.dumps({'message': f'PILOT_TICK price={price} {out}', 'event': 'PILOT_TICK', 'price': price, 'out': out, 'bb': [round(lo, 2), round(up, 2)],
                          'recovered': self.state['recovered']}), flush=True)
        return out

    def run(self):
        while not self._stop.is_set():
            try:
                self.step()
            except Exception as exc:                      # fail closed: keep API up, retry, never trade blind
                print(json.dumps({'message': f'PILOT_ERROR {type(exc).__name__}: {str(exc)[:160]}', 'level': 'error', 'event': 'PILOT_ERROR', 'error': f'{type(exc).__name__}: {str(exc)[:160]}'}), flush=True)
                self.state.update(state="DEGRADED", error=f"{type(exc).__name__}: {str(exc)[:160]}")
                try:
                    if self.engine:
                        self.engine.close()
                except Exception:
                    pass
                self.engine = None
            self._stop.wait(self.interval)

    def stop(self):
        self._stop.set()

    def snapshot(self):
        e = self.engine
        snap = dict(self.state)
        if e:
            try:
                snap.update(equity=e.equity(), open_position=e.open_position(), pending_order=e.pending_order(),
                            journal=e.journal()[-20:])
            except Exception as exc:
                snap["snapshot_error"] = type(exc).__name__
        return snap
