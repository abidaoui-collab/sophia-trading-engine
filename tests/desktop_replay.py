"""Test-only entry point mounted by the offline Docker smoke test; never in the image."""

import csv
from pathlib import Path
from windows.desk import application, DesktopPilot
from app.futures import PERP, PERIOD


class Replay(DesktopPilot):
    def __init__(self, target, schema, **_):
        with (
            Path(__file__)
            .with_name("fixtures")
            .joinpath("ethusdt-um-4h.csv")
            .open() as source
        ):
            rows = [[int(r[0]), *r[1:6], int(r[6])] for r in csv.reader(source)]
        self.t = rows[-1][0] / 1000 + 1800
        super().__init__(target, schema, rows=lambda: rows, clock=lambda: self.t)

    def _listen(self):
        if not self.feed.connected:
            self.feed.connected = True

    def _step(self):
        self.t += 2
        self._source(PERP)
        self._listen()
        if not Path("/data/test-feed-paused").exists():
            t = int(self.t * 1000)
            start = t // (PERIOD * 1000) * PERIOD * 1000
            for lane, kind, extra in [
                (
                    "kline_4h",
                    "kline",
                    dict(
                        k=dict(
                            t=start,
                            T=start + PERIOD * 1000 - 1,
                            o=2322,
                            c=2300,
                            h=2324,
                            l=2294,
                            x=False,
                            i="4h",
                            s="ETHUSDT",
                        )
                    ),
                ),
                ("markPrice@1s", "markPriceUpdate", dict(p=2299)),
                (
                    "aggTrade",
                    "aggTrade",
                    dict(T=t, p=2300, a=(self.feed.trade_id or 0) + 1),
                ),
            ]:
                self.feed.on_message(
                    dict(
                        stream="ethusdt@" + lane,
                        data=dict(e=kind, s="ETHUSDT", E=t, **extra),
                    )
                )
        else:
            self.t += 16
        return super()._step()


app = application(pilot_factory=Replay)
