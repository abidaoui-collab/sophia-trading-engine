"""Instrument coordinator for the production paper pilot; no credentials or exchange orders."""

import os
import threading
import urllib.error

from . import futures
from .feed import FeedCore, WsRunner
from .pilot import BASE, Pilot, WS_URL
from .strategy import bands, on_closed_4h


class AlignedPilot(Pilot):
    def __init__(
        self, *args, stale_after=15, rows=futures.fetch_rows, runner=WsRunner, **kwargs
    ):
        super().__init__(*args, interval=2, **kwargs)
        self.stale_after, self.rows, self.make_runner = stale_after, rows, runner
        self.source = None
        self.reconciled = None
        self.retry_at = 0
        self.state.update(
            requested_instrument=futures.PERP, migration="Checking the paper book"
        )

    def _source(self, name):
        if name == self.source:
            return
        if self.runner:
            self.runner.stop()
            self.runner = None
        self.source = name
        legacy_rest = (
            name == futures.SPOT and os.getenv("SOPHIA_FEED_MODE", "ws") != "ws"
        )
        self.interval = 15 if legacy_rest else 5 if name == futures.SPOT else 2
        self.feed = (
            None
            if legacy_rest
            else (FeedCore if name == futures.SPOT else futures.ContractFeed)(
                self.stale_after, self.clock
            )
        )
        self.candles = None
        self.candles_at = self.retry_at = 0
        self.reconciled = None
        self.state.update(
            instrument=name,
            last_price=None,
            last_tick_at=None,
            feed=None,
            feed_mode="rest" if legacy_rest else "ws",
            bb_upper=None,
            bb_lower=None,
            bb_ref_candle_open=None,
            last_signal=None,
            state="SYNCHRONIZING",
            data_source=BASE
            if legacy_rest
            else WS_URL
            if name == futures.SPOT
            else futures.STREAM,
        )

    def _listen(self):
        if not self.runner:
            self.runner = self.make_runner(self.feed, url=self.state["data_source"])
            threading.Thread(
                target=self.runner.run, daemon=True, name="contract-source"
            ).start()

    def _wait(self, message):
        self.state.update(
            state="FUTURES_NOT_READY",
            error=message,
            migration=message,
            feed=self.feed.snapshot(),
        )
        self.engine.feed_gap(self.clock(), message)

    def _step(self):
        if not self.engine:
            self.start_engine()
        e = self.engine
        slot = e.open_position() or e.pending_order()
        active = e.trade_instrument(slot) if slot else None
        if active not in (None, futures.SPOT, futures.PERP):
            raise ValueError("Unknown instrument on occupied book")
        if active == futures.SPOT:
            self._source(futures.SPOT)
            e.instrument, e.entries_enabled = futures.SPOT, False
            self.state["migration"] = (
                "Deferred: managing existing spot plan until flat. No new spot entries."
            )
            if self.feed:
                self._listen()
            return super()._step()
        self._source(futures.PERP)
        e.entries_enabled = False
        now = self.clock()
        generation = self.feed.generation
        key = (int(now // futures.PERIOD), generation)
        if self.reconciled != key:
            if now < self.retry_at:
                return self._wait(
                    self.state.get("error") or "Waiting for futures history"
                )
            try:
                rows = self.rows()
                now = self.clock()
                self.candles = futures.history(rows, now)
            except (ValueError, OSError, IndexError, TypeError) as exc:
                restricted = isinstance(exc, urllib.error.HTTPError) and exc.code == 451
                self.retry_at = now + (3600 if restricted else 10)
                return self._wait(
                    "Public Binance USD-M history unavailable (HTTP 451)"
                    if restricted
                    else "Missing or invalid USD-M 4H history; retrying"
                )
            if self.reconciled and generation != self.reconciled[1]:
                e.feed_gap(now, "USD-M reconnected or event gap; history reconciled")
            self.reconciled = (int(now // futures.PERIOD), generation)
            self.retry_at = 0
            self._listen()
        with self.feed.lock:
            now = self.clock()
            if self.reconciled != (
                int(now // futures.PERIOD),
                self.feed.generation,
            ) or not self.feed.ready(now):
                return self._wait(
                    "Waiting for synchronized contract trades, exchange mark and forming 4H kline"
                )
            snap = self.feed.snapshot()
            events, self.feed.events = self.feed.events, []
            last_price, risk_mark = self.feed.last_price, self.feed.mark
        if e.instrument != futures.PERP or e.get_meta("instrument") != futures.PERP:
            if not e.activate_futures(lambda: self.synchronized(self.clock())):
                return self._wait(
                    "Futures switch deferred: occupied book or stale data"
                )
        e.entries_enabled = True
        e.entry_feed_ready = lambda: self.synchronized(self.clock())
        candles = self.candles
        last = candles[-1]["open_ts"]
        upper, _, lower = bands([b["close"] for b in candles])
        # Only post-confirmation trades can fill a new automatic order.
        if not slot:
            events = []
        prior_bands = None
        for kind, price, mark, ts in events:
            if not 0 <= now - ts <= self.stale_after:
                e.feed_gap(now, "Buffered USD-M event too old to execute")
                continue
            if ts < last + futures.PERIOD:
                # Just before rollover, the previous completed band's reference applied.
                if prior_bands is None:
                    prior_bands = bands([b["close"] for b in candles[:-1]])
                hi, _, lo = prior_bands
            else:
                hi, lo = upper, lower
            e.tick(
                price, ts, hi, lo, risk_mark=mark, mark_only=kind == "markPriceUpdate"
            )
        if slot:
            e.tick(last_price, now, upper, lower, risk_mark=risk_mark, mark_only=True)
        if str(last) != e.get_meta("last_futures_candle_eval"):
            self.state["last_signal"] = on_closed_4h(e, futures.PERP, candles, now)
            e.set_meta("last_futures_candle_eval", last)
        e.set_meta("heartbeat", now)
        self.state.update(
            state="RUNNING",
            migration="USD-M active",
            error=None,
            feed=snap,
            last_price=last_price,
            last_tick_at=now,
            ticks=self.state["ticks"] + 1,
            bb_ref_candle_open=last,
            bb_upper=upper,
            bb_lower=lower,
        )

    def synchronized(self, now):
        with self.feed.lock:
            return (
                self.source == futures.PERP
                and self.reconciled
                == (int(now // futures.PERIOD), self.feed.generation)
                and self.feed.ready(now)
            )
