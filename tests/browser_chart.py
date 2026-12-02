"""Chart interactions against a disposable paper fixture: python -m tests.browser_chart."""

import os
from pathlib import Path
from playwright.sync_api import sync_playwright, expect
from tests.browser_v12 import fixture
from tests.browser_draft import drag


def run(browser, width, height):
    with fixture() as (case, url):
        # Give the fixture both candle directions without changing its closes/indicators.
        for i, b in enumerate(case.p.candles):
            if i % 2:
                b["open"] = b["close"] + 1
        p = browser.new_page(viewport={"width": width, "height": height})
        errors = []
        p.on("pageerror", lambda e: errors.append(str(e)))
        p.add_init_script(
            """window.axis=[];const f=CanvasRenderingContext2D.prototype.fillText;CanvasRenderingContext2D.prototype.fillText=function(...a){if(this.canvas.id==='rsiChart'){axis.push(a[0]);if(axis.length>100)axis.shift();}return f.apply(this,a)}"""
        )
        p.goto(url + "/dashboard/login")
        p.get_by_label("Access token").fill(case.operator)
        p.get_by_role("button", name="Sign in").click()
        p.wait_for_selector("#status.good")
        p.select_option("#draftMode", "ratio")
        expect(p.locator("#rsiRange")).to_have_text("0–100")
        assert {"0", "25", "50", "75", "100", "30", "70"} <= set(p.evaluate("axis"))
        assert p.locator("#priceDates span").count() >= 3
        h = p.locator("#rsiChart").bounding_box()["height"]
        assert h == (232 if width == 1280 else 210)
        expect(p.locator("#regime")).to_contain_text("SMA99")
        assert p.evaluate("document.documentElement.scrollWidth<=innerWidth")
        baseline = p.locator("#priceChart").evaluate("e=>e.toDataURL()")
        p.click("#rsiIn")
        expect(p.locator("#rsiRange")).not_to_have_text("0–100")
        p.click("#rsiOut")
        expect(p.locator("#rsiRange")).to_have_text("0–100")
        p.click("#rsiFit")
        expect(p.locator("#rsiRange")).not_to_have_text("0–100")
        bounds = p.evaluate("rsiBounds")
        extrema = p.evaluate(
            "planner.windowBars(state.series).flatMap(b=>[b.rsi,b.avg]).filter(Number.isFinite)"
        )
        assert bounds[0] <= min(extrema) <= max(extrema) <= bounds[1]
        p.click("#rsiReset")
        expect(p.locator("#rsiRange")).to_have_text("0–100")
        expect(p.locator("#bars")).to_have_text("64 bars")
        assert baseline == p.locator("#priceChart").evaluate("e=>e.toDataURL()")
        p.locator("#rsiChart").hover(position={"x": 90, "y": 60})
        read = p.locator("#inspectBar").inner_text()
        values = (
            p.locator("#rsiValue").inner_text(),
            p.locator("#avgValue").inner_text(),
        )
        assert "UTC · O" in read and all(v in read for v in values)
        p.mouse.wheel(0, -120)
        expect(p.locator("#rsiRange")).not_to_have_text("0–100")
        expect(p.locator("#bars")).to_have_text("64 bars")
        p.locator("#priceChart").hover(position={"x": 90, "y": 55})
        expect(p.locator("#inspectBar")).to_have_text(read)
        p.click("#rsiReset")
        p.click("#zoomIn")
        expect(p.locator("#bars")).to_have_text("45 bars")
        expect(p.locator("#rsiRange")).to_have_text("0–100")
        p.click("#backBars")
        p.click("#chartReset")
        p.locator(".annotations summary").click()
        p.locator("#show4H").uncheck()
        p.locator("#show4H").check()
        p.fill("#manualPrice", "1685")
        p.click("#manualForm button")
        expect(p.locator("#manualList button")).to_have_count(1)
        p.click("#manualList button")
        p.locator(".annotations summary").click()
        drag(p, "draftStop", -4)
        assert not case.e.events() and not errors
        if dest := os.getenv("SCREENSHOT_DIR"):
            p.fill("#draftStop", "1664")
            p.locator("#priceChart").hover(position={"x": 140, "y": 78})
            panel = p.locator(".market")
            panel.screenshot(path=str(Path(dest) / f"chart-{width}.png"))
        print(
            f"{width}×{height}: RSI {h}px, scale ticks + thresholds drawn, Fit/Reset/buttons/wheel independent, exact same crosshair candle on both panes, dates, manual levels and pointer SL drag passed."
        )
        p.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        b = pw.chromium.launch(
            executable_path=os.getenv("CHROMIUM_BINARY"), args=["--no-sandbox"]
        )
        run(b, 1280, 800)
        run(b, 390, 844)
        b.close()
