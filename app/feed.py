"""Public Binance trade WebSocket price feed (market data only; no account access, no orders).

FeedCore is pure and deterministic (injected clock). It dedupes trades by id, keeps the ordered
sequence of local price extremes since the last drain (so an intrabar band crossing between two
monitor ticks is not lost), and reports staleness. WsRunner owns the connection with reconnect/backoff.
"""
import json
import math
import threading
import time
from collections import deque

WS_URL = "wss://data-stream.binance.vision/ws/ethusdt@trade"
MAX_PATH = 500


class FeedCore:
    def __init__(self, stale_after=15.0, clock=time.time, dedupe_size=5000):
        self.stale_after, self.clock = stale_after, clock
        self.lock = threading.RLock()
        self.last_price = None
        self.last_msg_at = None
        self.connected = False
        self.stats = {"messages": 0, "duplicates": 0, "invalid": 0, "reconnects": 0, "disconnects": 0, "connect_errors": 0}
        self._seen, self._seen_q = set(), deque(maxlen=dedupe_size)
        self._path = []          # zigzag turning points since last drain, in order
        self._dir = 0

    # -- ingestion
    def on_message(self, raw):
        """Returns True if the trade was accepted. Malformed, non-trade and duplicate events are dropped."""
        try:
            v = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
            if v.get("e") != "trade":
                raise ValueError("not a trade")
            price, tid = float(v["p"]), int(v["t"])
            if not math.isfinite(price) or price <= 0:
                raise ValueError("bad price")
        except Exception:
            with self.lock:
                self.stats["invalid"] += 1
            return False
        with self.lock:
            if tid in self._seen:
                self.stats["duplicates"] += 1
                return False
            if len(self._seen_q) == self._seen_q.maxlen:
                self._seen.discard(self._seen_q[0])
            self._seen_q.append(tid); self._seen.add(tid)
            self.stats["messages"] += 1
            if self.last_msg_at is not None and self.clock()-self.last_msg_at > self.stale_after:
                self.stats['silences'] = self.stats.get('silences',0)+1
            self.last_msg_at = self.clock()
            self.last_price = price
            self._add_point(price)
        return True

    def _add_point(self, price):
        p = self._path
        if not p:
            p.append(price); self._dir = 0; return
        if price == p[-1]:
            return
        d = 1 if price > p[-1] else -1
        if len(p) == 1 or d == self._dir:
            if len(p) > 1:
                p[-1] = price            # extend the current monotone leg
            else:
                p.append(price)
        else:
            p.append(price)              # direction change: previous point was a turning point
        self._dir = d
        if len(p) > MAX_PATH:            # bound memory: keep first, hi/lo in order of occurrence, last
            self.stats['compressed'] = self.stats.get('compressed',0)+1
            hi, lo = max(p), min(p)
            ih, il = p.index(hi), p.index(lo)
            mid = [hi, lo] if ih < il else [lo, hi]
            self._path = [p[0]] + mid + [p[-1]]
            self._dir = 1 if self._path[-1] > self._path[-2] else -1

    # -- consumption
    def drain(self):
        """(prices_in_order, status). status: OK | STALE | NO_DATA. Stale/no data => caller must not act."""
        with self.lock:
            now = self.clock()
            if self.last_msg_at is None:
                return [], "NO_DATA"
            if now - self.last_msg_at > self.stale_after:
                return [], "STALE"       # keep the path: it is discarded only after a fresh message arrives
            path, self._path, self._dir = self._path, [], 0
            if not path and self.last_price is not None:
                path = [self.last_price]
            return path, "OK"

    def reset_path(self):
        with self.lock:
            self._path, self._dir = [], 0

    def snapshot(self):
        with self.lock:
            age = None if self.last_msg_at is None else round(self.clock() - self.last_msg_at, 2)
            return {"connected": self.connected, "last_msg_age_s": age, "last_price": self.last_price,
                    "stale": age is None or age > self.stale_after, **self.stats}


class WsRunner:
    """Connection loop. `connector(url)` returns an object with recv(timeout) and close();
    recv raises TimeoutError on silence and any other exception on a broken connection."""

    def __init__(self, core, connector=None, url=WS_URL, sleep=None, backoff_max=30.0, recv_timeout=10.0,
                 silence_limit=30.0, clock=time.time):
        self.core, self.url, self.backoff_max = core, url, backoff_max
        self.recv_timeout, self.silence_limit, self.clock = recv_timeout, silence_limit, clock
        self.connector = connector or self._default_connector
        self._stop = threading.Event()
        self.sleep = sleep or (lambda s: self._stop.wait(s))
        self.delays = []         # backoff delays actually used (observable in tests/logs)

    @staticmethod
    def _default_connector(url):
        from websockets.sync.client import connect
        return connect(url, open_timeout=10, ping_interval=20, ping_timeout=20, max_size=2 ** 20)

    def stop(self):
        self._stop.set()

    def run(self, max_connects=None):
        backoff, connects = 1.0, 0
        while not self._stop.is_set() and (max_connects is None or connects < max_connects):
            connects += 1
            got_message = False
            try:
                ws = self.connector(self.url)
            except Exception as exc:
                self.core.stats["connect_errors"] += 1
                self._log("WS_CONNECT_ERROR", f"{type(exc).__name__}: {str(exc)[:100]}", backoff)
                self._wait(backoff); backoff = min(backoff * 2, self.backoff_max)
                continue
            self.core.connected = True
            if connects > 1:
                self.core.stats["reconnects"] += 1
            self._log("WS_CONNECTED", self.url, 0)
            last_rx = self.clock()
            try:
                while not self._stop.is_set():
                    try:
                        raw = ws.recv(timeout=self.recv_timeout)
                    except TimeoutError:
                        if self.clock() - last_rx > self.silence_limit:
                            raise ConnectionError("silent feed; forcing reconnect")
                        continue
                    last_rx = self.clock()
                    if self.core.on_message(raw):
                        if not got_message:
                            got_message, backoff = True, 1.0      # healthy connection resets backoff
            except Exception as exc:
                self.core.stats["disconnects"] += 1
                self._log("WS_DISCONNECTED", f"{type(exc).__name__}: {str(exc)[:100]}", backoff)
            finally:
                self.core.connected = False
                try:
                    ws.close()
                except Exception:
                    pass
            if self._stop.is_set():
                break
            self._wait(backoff); backoff = min(backoff * 2, self.backoff_max)

    def _wait(self, s):
        self.delays.append(s)
        self.sleep(s)

    def _log(self, event, detail, backoff):
        print(json.dumps({"message": f"{event} {detail} backoff={backoff}", "event": event}), flush=True)
