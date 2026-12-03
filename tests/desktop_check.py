"""Runs inside a disposable, no-egress Compose test book. Never targets a host argument."""

import json
import http.client
import sys
import time
from pathlib import Path
from urllib.parse import urlencode
from contextlib import closing

cookie = ""


def req(method, path, body=None, form=False):
    headers = {
        "Origin": "http://localhost:8000",
        "Cookie": cookie,
        "X-Sophia-Action": "paper",
        "Content-Type": "application/x-www-form-urlencoded"
        if form
        else "application/json",
    }
    with closing(http.client.HTTPConnection("localhost", 8000, timeout=10)) as c:
        c.request(
            method,
            path,
            urlencode(body) if form else json.dumps(body) if body else None,
            headers,
        )
        r = c.getresponse()
        raw = r.read()
        return r.status, raw, r.getheader("set-cookie", "")


def login(role):
    global cookie
    status, _, c = req(
        "POST",
        "/dashboard/login",
        {"token": Path("/data", role + ".key").read_text()},
        True,
    )
    assert status == 303 and "secure" in c.lower() and "httponly" in c.lower()
    cookie = c.split(";")[0]


def ready(want):
    for _ in range(40):
        h = json.loads(req("GET", "/health")[1])
        assert h["paper_only"] and not h["real_orders_enabled"]
        if h["market_ready"] is want:
            return
        time.sleep(0.5)
    raise AssertionError("expected market readiness " + str(want))


if __name__ == "__main__":
    assert req("GET", "/dashboard/state")[0] == 401
    ready(True)
    login("viewer")
    d = dict(
        side="LONG",
        limit_price=2280,
        expiry_minutes=30,
        request_id="aab06309-0284-4ace-a4bb-65135296e27a",
    )
    assert req("POST", "/dashboard/limit", d)[0] == 403
    login("operator")
    state = json.loads(req("GET", "/dashboard/state")[1])
    assert state["instrument"] == "BINANCE:ETHUSDT.P"
    resumed = sys.argv[1] == "resumed"
    assert bool(state["pending"]) == resumed
    status, data, _ = req("POST", "/dashboard/limit", d)
    r = json.loads(data)
    assert (
        status == 200
        and r["status"] == "PENDING"
        and bool(r.get("idempotent")) == resumed
    )
    if resumed:
        Path("/data/test-feed-paused").touch()
        ready(False)
        d["request_id"] = "aab06309-0284-4ace-a4bb-65135296e27b"
        assert req("POST", "/dashboard/limit", d)[0] == 409
    print(
        "PASS: "
        + sys.argv[1]
        + "; auth, local book, separate instrument and paper flags checked"
    )
