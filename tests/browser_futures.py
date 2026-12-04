"""Isolated Chromium replay of 2024-01-31 20:39 UTC Binance ETHUSDT perpetual."""

import os
from pathlib import Path
from unittest.mock import Mock
from playwright.sync_api import expect, sync_playwright
from app.alignment import AlignedPilot
from tests.browser_v12 import fixture
from tests.test_futures import archive, push


def replay(c):
    rows = archive()
    c.t = 1706733540
    p = AlignedPilot(
        c.target, c.schema, rows=lambda: rows, runner=Mock(), clock=lambda: c.t
    )
    c.p = p
    p.engine = c.e
    p.step()
    f = p.feed
    f.connected = True
    k = dict(
        s="ETHUSDT",
        i="4h",
        t=1706731200000,
        T=1706745599999,
        o=2322.35,
        h=2323.74,
        l=2294,
        c=2300.83,
        x=False,
    )
    push(f, c.t, "kline", k=k)
    push(f, c.t, "aggTrade", p=2300.83, T=c.t * 1000, a=1)
    push(f, c.t, "markPriceUpdate", p=2300.64061742)
    p.step()
    return k


def run(browser, width, height):
    with fixture() as (c, url):
        k = replay(c)
        page = browser.new_page(viewport=dict(width=width, height=height))
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(url + "/dashboard/login")
        page.get_by_label("Access token").fill(c.operator)
        page.get_by_role("button", name="Sign in").click()
        page.wait_for_selector("#status.good")
        expect(page.locator("#instrumentName")).to_have_text("BINANCE:ETHUSDT.P")
        expect(page.locator("#liveBar")).to_contain_text("RSI 49.15")
        expect(page.locator("#liveBar")).to_contain_text("RSI-SMA 59.41")
        expect(page.locator("#marketSource")).to_contain_text("2,300.64")
        expect(page.locator("#gates li")).to_have_count(7)
        closed = page.locator("#closedBar").inner_text()
        initial = page.locator("#barClock").inner_text()
        expect(page.locator("#barClock")).not_to_have_text(initial, timeout=4000)
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        page.locator(".market").evaluate("(e)=>window.scrollTo(0,e.offsetTop-8)")
        if dest := os.getenv("SCREENSHOT_DIR"):
            page.screenshot(path=str(Path(dest) / f"futures-{width}.png"))
        with c.p.lock:
            c.t += 2
            push(c.p.feed, c.t, "kline", k=dict(k, c=2308))
            c.p.step()
        page.evaluate("refresh()")
        expect(page.locator("#liveBar")).to_contain_text("2308.00")
        expect(page.locator("#closedBar")).to_have_text(closed)
        c.t += 16
        page.evaluate("refresh()")
        expect(page.locator("#liveBar")).to_have_text("Awaiting synchronized candles")
        expect(page.locator("#chartTrade")).to_be_disabled()
        assert not c.e.events() and not errors
        page.close()
        print(
            f"{width}x{height}: fresh, countdown, forming update only, stale lock; no orders"
        )


if __name__ == "__main__":
    with sync_playwright() as pw:
        b = pw.chromium.launch(
            executable_path=os.getenv("CHROMIUM_BINARY"), args=["--no-sandbox"]
        )
        run(b, 1280, 800)
        run(b, 390, 844)
        b.close()
