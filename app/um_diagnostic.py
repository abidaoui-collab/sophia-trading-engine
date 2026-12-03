"""Temporary V12.1 observation only. Fixed origins, no DB, SDK, proxy or request-supplied inputs."""

import http.client
import inspect
import json
import logging
import math
import subprocess
import sys
import time
from datetime import datetime, timezone

HOST = "fapi.binance.com"
KLINES = "/fapi/v1/klines?symbol=ETHUSDT&interval=4h&limit=501"
MARK = "/fapi/v1/premiumIndex?symbol=ETHUSDT"
STREAM = (
    "wss://fstream.binance.com/market/stream?streams="
    "ethusdt@aggTrade/ethusdt@kline_4h/ethusdt@markPrice@1s"
)
H4 = 14400000
RESULT = {"state": "not_started"}


def get(path):
    assert path in (KLINES, MARK)
    conn = http.client.HTTPSConnection(HOST, timeout=5)
    try:
        conn.request("GET", path)
        r = conn.getresponse()  # direct TLS; no redirects, auth, cookies or proxies
        if r.status != 200:
            return r.status, None  # never read or log a rejection body
        body = r.read(192001)
        if len(body) > 192000:
            return r.status, None
        return r.status, json.loads(body)
    except (OSError, ValueError, http.client.HTTPException):
        return None, None
    finally:
        conn.close()


def px(n):
    p = float(n)
    if not math.isfinite(p) or p <= 0:
        raise ValueError("price")
    return p


def bars(rows, ms):
    current = ms // H4 * H4
    batch = [
        (int(r[0]), *map(px, r[1:5]))
        for r in rows
        if r[0] < current and r[6] == r[0] + H4 - 1
    ][-500:]
    if (
        len(batch) != 500
        or batch[-1][0] != current - H4
        or any(
            r[0] != current - (500 - i) * H4
            or not r[3] <= min(r[1], r[4]) <= max(r[1], r[4]) <= r[2]
            for i, r in enumerate(batch)
        )
    ):
        raise ValueError("history")
    return batch


def capture(getter=get, connector=None, rollover=False):
    from websockets.sync.client import connect
    from websockets.exceptions import InvalidStatus

    connector = connector or connect
    ks, rows = getter(KLINES)
    ps, premium = getter(MARK)
    result = dict(klines_http=ks, premium_index_http=ps, ws="not_attempted")
    if 451 in (ks, ps):
        return dict(result, state="http_451")
    if (ks, ps) != (200, 200):
        return dict(result, state="rest_unavailable")
    try:
        ms = int(time.time() * 1000)
        batch = bars(rows, ms)
        if premium["symbol"] != "ETHUSDT" or not 0 <= ms - premium["time"] <= 15000:
            raise ValueError("premium")
        result.update(
            history=len(batch),
            confirmed_4h=batch[-1],
            rest_mark=px(premium["markPrice"]),
        )
        options = dict(
            open_timeout=5, close_timeout=1, max_size=16384, compression=None
        )
        if "proxy" in inspect.signature(connect).parameters:
            options["proxy"] = None
        lanes = {}
        final = None
        first_bucket = ms // H4 * H4
        deadline = time.monotonic() + (23 if rollover else 8)
        with connector(STREAM, **options) as ws:
            result["ws"] = "connected"
            for _ in range(4000):
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                msg = json.loads(ws.recv(timeout=left))
                d = msg["data"]
                lane = msg["stream"]
                now = int(time.time() * 1000)
                if d["s"] != "ETHUSDT" or not 0 <= now - d["E"] <= 15000:
                    continue
                if (
                    lane == "ethusdt@aggTrade"
                    and d["e"] == "aggTrade"
                    and 0 <= now - d["T"] <= 15000
                ):
                    lanes["trade"] = (d["E"], px(d["p"]))
                elif lane == "ethusdt@markPrice@1s" and d["e"] == "markPriceUpdate":
                    lanes["mark"] = (d["E"], px(d["p"]))
                elif lane == "ethusdt@kline_4h" and d["e"] == "kline":
                    k = d["k"]
                    bar = (k["t"], *map(px, [k["o"], k["h"], k["l"], k["c"]]))
                    if (
                        k["s"] != "ETHUSDT"
                        or k["i"] != "4h"
                        or k["T"] != k["t"] + H4 - 1
                        or not bar[3]
                        <= min(bar[1], bar[4])
                        <= max(bar[1], bar[4])
                        <= bar[2]
                    ):
                        continue
                    if k["x"] is True and k["t"] == first_bucket:
                        final = bar
                    elif k["x"] is False and k["t"] == now // H4 * H4:
                        lanes["kline"] = (d["E"], bar)
                if len(lanes) == 3 and all(
                    0 <= now - v[0] <= 15000 for v in lanes.values()
                ):
                    if not rollover or (
                        final and lanes["kline"][1][0] == first_bucket + H4
                    ):
                        break
            else:
                return dict(result, state="message_limit")
        now = int(time.time() * 1000)
        if (
            len(lanes) != 3
            or any(not 0 <= now - v[0] <= 15000 for v in lanes.values())
            or lanes["kline"][1][0] != now // H4 * H4
        ):
            return dict(result, state="missing_current_lane")
        result.update(
            last_trade=lanes["trade"],
            exchange_mark=lanes["mark"],
            forming_4h=lanes["kline"],
        )
        if rollover:
            if not final or lanes["kline"][1][0] != first_bucket + H4:
                return dict(result, state="rollover_unverified")
            status, rows = getter(KLINES)
            result["reconcile_http"] = status
            if status != 200 or bars(rows, int(time.time() * 1000))[-1] != final:
                return dict(result, state="rollover_unverified")
            result["reconciled_4h"] = final
        return dict(result, state="verified")
    except InvalidStatus as exc:
        return dict(result, state="ws_denied", ws_http=exc.response.status_code)
    except Exception as exc:
        return dict(
            result, state="unverified", error=type(exc).__name__
        )  # never raw error/headers/payload


def run_once(rollover=False):
    global RESULT
    try:
        child = subprocess.run(
            [
                sys.executable,
                "-m",
                "app.um_diagnostic",
                *(["rollover"] if rollover else []),
            ],
            env={},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=45,
            check=True,
        )
        payload = json.loads(child.stdout)
    except Exception as exc:
        payload = dict(state="probe_failed", error=type(exc).__name__)
    RESULT = dict(
        payload,
        utc=datetime.now(timezone.utc).isoformat(),
        phase="rollover" if rollover else "initial",
    )
    print(
        json.dumps(
            {"message": "UM_DIAGNOSTIC " + json.dumps(RESULT), "event": "UM_DIAGNOSTIC"}
        ),
        flush=True,
    )
    return RESULT["state"]


def worker():
    if run_once() == "verified":
        # At most one more short check, straddling the next UTC 4H boundary.
        delay = 14400 - time.time() % 14400 - 7
        if delay > 0:
            time.sleep(delay)
        run_once(rollover=True)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    print(json.dumps(capture(rollover=sys.argv[1:] == ["rollover"])))
