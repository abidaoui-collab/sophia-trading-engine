"""Run separately: python -m tests.browser_v12 (Playwright/Chromium required).
Six loopback-only books. No production URLs, API credentials or exchange feeds.
"""

import math
import os
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from playwright.sync_api import expect, sync_playwright

from tests.test_dashboard import Console, dashboard_router, FOUR_H


@contextmanager
def fixture():
    case = Console()
    case.setUp()
    case.t = int(time.time())
    for i, candle in enumerate(case.p.candles):
        px = 1680 + 14 * math.sin(i * 0.21) + 4 * math.cos(i * 0.36)
        candle.update(
            open_ts=(case.t // FOUR_H - 100 + i) * FOUR_H,
            open=px - 2,
            close=px,
            low=px - 4,
            high=px + 3,
        )
    case.p.state.update(last_price=1680, last_tick_at=case.t)
    app = FastAPI()
    app.include_router(dashboard_router(lambda: case.p))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]})
    thread.start()
    try:
        for _ in range(150):
            if server.started:
                break
            time.sleep(0.02)
        yield case, f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join()
        case.tearDown()
        case.doCleanups()


def check(browser, side, lev, images):
    with fixture() as (c, url):
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(url + "/dashboard/login")
        page.get_by_label("Access token").fill(c.operator)
        page.get_by_role("button", name="Sign in").click()
        page.wait_for_selector("#status.good")
        page.select_option("#draftSide", side)
        page.select_option("#chartMethod", "MARKET")
        page.select_option("#exitMode", "BB_TRAIL")
        page.select_option("#draftMode", "ratio")
        page.select_option("#leverage", str(lev))
        if side == "LONG" and lev == 3:
            chart = page.locator("#priceChart")
            chart.scroll_into_view_if_needed()
            box = chart.bounding_box()
            y = page.evaluate(
                """()=>{const vals=state.series.slice(-64).flatMap(b=>['upper','middle','lower','sma','high','low'].map(k=>b[k]).filter(Number.isFinite));const [lo,hi]=planner.viewport([Math.min(...vals),Math.max(...vals)]);return 5+(hi-Number(document.querySelector('#draftStop').value))/(hi-lo)*(document.querySelector('#priceChart').clientHeight-12)}"""
            )
            stop = page.input_value("#draftStop")
            x = box["x"] + 70
            page.mouse.move(x, box["y"] + y)
            page.mouse.down()
            page.mouse.move(x, box["y"] + y - 6, steps=4)
            page.mouse.up()
            assert page.input_value("#draftStop") != stop
        page.locator("#allocation").fill("65")
        click = "#chartTrade" if side == "LONG" else "#previewDraft"
        page.click(click)
        expect(page.locator("#confirmTrade")).to_be_enabled()
        page.locator("#allocation").fill("70")
        expect(page.locator("#confirmTrade")).to_be_disabled()
        page.click(click)
        expect(page.locator("#confirmTrade")).to_be_enabled()
        expect(page.locator("#priceRail")).to_contain_text("Reviewed entry")
        if images and side == "LONG" and lev == 3:
            page.locator(".grid").evaluate("(e)=>window.scrollTo(0,e.offsetTop-10)")
            page.screenshot(path=str(images / "v12-review.png"))
        assert not c.e.events()
        page.once("dialog", lambda d: d.dismiss())
        page.click("#confirmTrade")
        assert not c.e.events()
        page.once("dialog", lambda d: d.accept())
        page.click("#confirmTrade")
        expect(page.locator("#priceRail")).to_contain_text("Live net")
        pos = c.e.open_position()
        assert (
            pos
            and c.e.position_plan(pos)["leverage"] == lev
            and c.e.position_plan(pos)["allocation_pct"] == 70
        )
        sign = 1 if side == "LONG" else -1
        with c.p.lock:
            c.t += 5
            mark = 1680 * (1 + sign * 0.012)
            c.p.state.update(last_tick_at=c.t, last_price=mark)
            c.e.tick(mark, c.t, 1730, 1620)
        page.evaluate("refresh()")
        expect(page.locator("#diary")).to_contain_text("trail activated")
        if images and side == "LONG" and lev == 3:
            page.locator(".grid").evaluate("(e)=>window.scrollTo(0,e.offsetTop-10)")
            page.screenshot(path=str(images / "v12-book.png"))
        page.once("dialog", lambda d: d.accept())
        page.click("#chartClose")
        page.get_by_role("button", name="View path").click()
        expect(page.locator("#tradeDetail")).to_contain_text("MFE / peak")
        expect(page.locator("#tradeDetail")).not_to_contain_text("not observed")
        csv = page.request.get(
            url + page.locator("#tradeDetail a").get_attribute("href")
        )
        assert csv.ok and "+03:00" in csv.text()
        expect(page.locator("#diary")).to_contain_text("cooldown started")
        if images and side == "LONG" and lev == 3:
            page.locator(".panel.journal").screenshot(
                path=str(images / "v12-journal.png")
            )
            page.set_viewport_size({"width": 390, "height": 844})
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        assert not errors
        print(
            f"{side} {lev}x: review, edit, cancel, confirm, activation, chart close, history and CSV passed"
        )
        page.close()


if __name__ == "__main__":
    images = (
        Path(os.environ["SCREENSHOT_DIR"]) if os.environ.get("SCREENSHOT_DIR") else None
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=os.getenv("CHROMIUM_BINARY"), args=["--no-sandbox"]
        )
        for side in ("LONG", "SHORT"):
            for lev in (1, 2, 3):
                check(browser, side, lev, images)
        browser.close()
