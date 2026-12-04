"""Read-only USD-M preflight for an authorized runtime. No ledger, account or orders."""

import argparse
import json
import time
from urllib.error import HTTPError

from . import futures
from .feed import WsRunner


def check(seconds=30):
    bars = futures.history(futures.fetch_rows(), time.time())
    feed = futures.ContractFeed()
    deadline = time.monotonic() + seconds
    with WsRunner._default_connector(futures.STREAM) as ws:
        feed.connected = True
        while time.monotonic() < deadline:
            try:
                feed.on_message(
                    ws.recv(timeout=min(2, max(0, deadline - time.monotonic())))
                )
            except TimeoutError:
                continue
            now = time.time()
            if (
                feed.ready(now)
                and bars[-1]["open_ts"] + futures.PERIOD == feed.forming["open_ts"]
            ):
                return dict(
                    instrument=futures.PERP,
                    as_of=now,
                    confirmed=bars[-1],
                    forming=feed.forming,
                    warmup=len(bars),
                    last_trade=feed.last_price,
                    exchange_mark=feed.mark,
                )
    raise ValueError(
        "No synchronized current USD-M kline, trade and mark within timeout"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    try:
        print(json.dumps(check(), sort_keys=True))
    except HTTPError as exc:
        raise SystemExit(f"USD-M REST unavailable: HTTP {exc.code}") from None
    except Exception as exc:
        raise SystemExit(
            f"USD-M preflight failed: {type(exc).__name__}: {exc}"
        ) from None
