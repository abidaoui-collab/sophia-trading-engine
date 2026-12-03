"""Public USD-M contract data only. No account endpoints or alternate spot source."""

import json
import math
import threading
import time
import urllib.request

SPOT = "BINANCE:ETHUSDT (spot)"
PERP = "BINANCE:ETHUSDT.P"
PERIOD = 14400
REST = "https://fapi.binance.com/fapi/v1/klines?symbol=ETHUSDT&interval=4h&limit=501"
STREAM = (
    "wss://fstream.binance.com/market/stream?streams="
    "ethusdt@aggTrade/ethusdt@markPrice@1s/ethusdt@kline_4h"
)


def number(value):
    try:
        n = float(value)
    except (ValueError, TypeError) as exc:
        raise ValueError("missing or invalid contract price") from exc
    if not math.isfinite(n) or n <= 0:
        raise ValueError("invalid contract price")
    return n


def bar(start, end, o, h, l, c):
    if start % (PERIOD * 1000) or end != start + PERIOD * 1000 - 1:
        raise ValueError("unaligned 4H bar")
    o, h, l, c = map(number, (o, h, l, c))
    if not l <= min(o, c) <= max(o, c) <= h:
        raise ValueError("invalid OHLC")
    return dict(open_ts=start // 1000, open=o, high=h, low=l, close=c)


def history(rows, now, minimum=500):
    current = int(now // PERIOD) * PERIOD
    bars = [bar(r[0], r[6], *r[1:5]) for r in rows]
    if any(b["open_ts"] != a["open_ts"] + PERIOD for a, b in zip(bars, bars[1:])):
        raise ValueError("missing or duplicate futures 4H bar")
    if bars and bars[-1]["open_ts"] > current:
        raise ValueError("future 4H bar")
    closed = [b for b in bars if b["open_ts"] < current]
    if len(closed) < minimum or closed[-1]["open_ts"] != current - PERIOD:
        raise ValueError("futures history stale or not warmed up")
    return closed[-minimum:]


def fetch_rows():
    with urllib.request.urlopen(REST, timeout=6) as response:
        return json.load(response)


class ContractFeed:
    """A reconnect invalidates all three channels. Only contemporary paired prices act."""

    def __init__(self, stale_after=15, clock=time.time):
        self.clock, self.stale_after = clock, stale_after
        self.lock = threading.RLock()
        self.stats = dict(
            invalid=0,
            duplicates=0,
            messages=0,
            reconnects=0,
            disconnects=0,
            connect_errors=0,
            gaps=0,
        )
        self._connected = False
        self.generation = 0
        self.clear()

    def clear(self):
        self.times, self.events = {}, []
        self.last_price = self.mark = self.forming = self.trade_id = None

    @property
    def connected(self):
        return self._connected

    @connected.setter
    def connected(self, value):
        with self.lock:
            self.clear()
            self.generation += 1
            self._connected = value

    def on_message(self, raw):
        with self.lock:
            try:
                packet = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
                v = packet["data"]
                kind = v["e"]
                t = v["E"] / 1000
                now = self.clock()
                stream = {
                    "aggTrade": "ethusdt@aggTrade",
                    "markPriceUpdate": "ethusdt@markPrice@1s",
                    "kline": "ethusdt@kline_4h",
                }[kind]
                if (
                    not self.connected
                    or packet["stream"] != stream
                    or v["s"] != "ETHUSDT"
                    or not 0 <= now - t <= self.stale_after
                ):
                    raise ValueError("unexpected stream or stale event")
                if t < self.times.get(kind, 0):
                    raise ValueError("out-of-order event")
                if kind == "aggTrade":
                    px, tid = number(v["p"]), int(v["a"])
                    if not 0 <= now - v["T"] / 1000 <= self.stale_after:
                        raise ValueError("stale contract trade")
                    if self.trade_id is not None and tid <= self.trade_id:
                        self.stats["duplicates"] += 1
                        return False
                elif kind == "markPriceUpdate":
                    px = number(v["p"])
                else:
                    k = v["k"]
                    b = bar(k["t"], k["T"], k["o"], k["h"], k["l"], k["c"])
                    if (
                        k["s"] != "ETHUSDT"
                        or k["i"] != "4h"
                        or type(k["x"]) is not bool
                    ):
                        raise ValueError("wrong candle")
                    if not k["x"] and b["open_ts"] != int(now // PERIOD) * PERIOD:
                        raise ValueError("wrong forming interval")
                skipped = (
                    kind == "aggTrade"
                    and self.trade_id is not None
                    and tid != self.trade_id + 1
                )
                if (
                    skipped
                    or (kind in self.times and t - self.times[kind] > self.stale_after)
                    or len(self.events) >= 8192
                ):
                    self.clear()
                    self.generation += 1
                    self.stats["gaps"] += 1
                self.times[kind] = t
                if kind == "aggTrade":
                    self.last_price, self.trade_id = px, tid
                elif kind == "markPriceUpdate":
                    self.mark = px
                elif not k["x"]:
                    self.forming = b
                elif self.forming and self.forming["open_ts"] == b["open_ts"]:
                    self.forming = None  # REST, not the forming stream, commits a close
                if kind != "kline" and self.ready(now):
                    # Arrival order is the order visible to this paper book. Each lane's
                    # exchange timestamps above gate freshness and replay independently.
                    point = (kind, self.last_price, self.mark, now)
                    prev = self.events
                    if (
                        len(prev) >= 2
                        and prev[-2][0] == prev[-1][0] == kind == "aggTrade"
                        and prev[-2][3] // PERIOD == now // PERIOD
                        and prev[-2][2] == prev[-1][2] == self.mark
                        and (px - prev[-1][1]) * (prev[-1][1] - prev[-2][1]) > 0
                    ):
                        prev[-1] = point
                    else:
                        prev.append(point)
                self.stats["messages"] += 1
                return True
            except (KeyError, TypeError, ValueError, OverflowError):
                self.stats["invalid"] += 1
                return False

    def ready(self, now):
        return (
            self.connected
            and self.forming is not None
            and self.forming["open_ts"] == int(now // PERIOD) * PERIOD
            and len(self.times) == 3
            and all(0 <= now - t <= self.stale_after for t in self.times.values())
        )

    def snapshot(self):
        with self.lock:
            now = self.clock()
            return dict(
                connected=self.connected,
                stale=not self.ready(now),
                last_price=self.last_price,
                valid_until=min(self.times.values()) + self.stale_after
                if len(self.times) == 3
                else None,
                exchange_mark=self.mark,
                forming=self.forming,
                generation=self.generation,
                last_msg_age_s=round(now - max(self.times.values()), 2)
                if self.times
                else None,
                **self.stats,
            )

    def reset_path(self):
        with self.lock:
            self.events.clear()
