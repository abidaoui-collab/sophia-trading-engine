"""Desktop-only network boundary: two fixed public REST resources and one WS stream."""

import http.client
import json
import time
from contextlib import closing

from websockets.sync.client import connect
from app import futures
from app.feed import WsRunner

HOST = "fapi.binance.com"
KLINES = "/fapi/v1/klines?symbol=ETHUSDT&interval=4h&limit=501"
PREMIUM = "/fapi/v1/premiumIndex?symbol=ETHUSDT"


def public_json(path):
    if path not in (KLINES, PREMIUM):
        raise ValueError("Unknown market resource")
    with closing(http.client.HTTPSConnection(HOST, timeout=6)) as conn:
        conn.request("GET", path)
        with conn.getresponse() as response:
            if response.status != 200:
                from urllib.error import HTTPError

                raise HTTPError(
                    "https://" + HOST + path,
                    response.status,
                    "Binance public REST",
                    {},
                    None,
                )
            raw = response.read(256001)
            if len(raw) > 256000:
                raise ValueError("Oversized market response")
            return json.loads(raw)


def direct_ws(url):
    if url != futures.STREAM:
        raise ValueError("Unexpected WebSocket destination")
    return connect(
        url, proxy=None, open_timeout=6, close_timeout=1, max_size=32768, max_queue=16
    )


def runner(feed, url):
    return WsRunner(feed, url=url, connector=direct_ws)


def check(get=public_json, ws_connect=direct_ws, clock=time.time, seconds=25):
    rows = get(KLINES)
    history = futures.history(rows, clock())
    premium = get(PREMIUM)
    if (
        premium["symbol"] != "ETHUSDT"
        or not 0 <= clock() - premium["time"] / 1000 <= 15
    ):
        raise ValueError("Wrong symbol or stale REST mark; verify the PC clock")
    futures.number(premium["markPrice"])
    feed = futures.ContractFeed(clock=clock)
    deadline = time.monotonic() + seconds
    with ws_connect(futures.STREAM) as ws:
        feed.connected = True
        while time.monotonic() < deadline:
            try:
                accepted = feed.on_message(
                    ws.recv(timeout=max(0.001, min(2, deadline - time.monotonic())))
                )
            except TimeoutError:
                continue
            now = clock()
            if accepted and feed.ready(now):
                if history[-1]["open_ts"] + futures.PERIOD != feed.forming["open_ts"]:
                    raise ValueError(
                        "4H rollover during preflight; run again for a reconciled window"
                    )
                return dict(
                    status="PASS",
                    instrument=futures.PERP,
                    closed_bars=len(history),
                    confirmed_open_utc_s=history[-1]["open_ts"],
                    forming_open_utc_s=feed.forming["open_ts"],
                    rest_mark=float(premium["markPrice"]),
                    trade=feed.last_price,
                    ws_mark=feed.mark,
                    age_seconds={
                        key: round(now - stamp, 3) for key, stamp in feed.times.items()
                    },
                )
    raise ValueError(
        "Timed out waiting for fresh aggTrade, markPriceUpdate and current 4H kline; accepted lanes: "
        + ", ".join(sorted(feed.times))
    )


if __name__ == "__main__":
    from urllib.error import HTTPError
    from websockets.exceptions import InvalidStatus

    try:
        print(json.dumps(check(), indent=2))
    except (HTTPError, InvalidStatus) as exc:
        code = exc.code if isinstance(exc, HTTPError) else exc.response.status_code
        raise SystemExit(
            f"FAIL: Binance returned HTTP {code}; stop if access is restricted."
        ) from None
    except Exception as exc:
        raise SystemExit(f"FAIL: {exc.__class__.__name__}: {exc}") from None
