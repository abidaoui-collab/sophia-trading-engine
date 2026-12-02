"""Real pointer events, loopback paper ledger. Run: python -m tests.browser_draft."""

import os
from math import floor
from playwright.sync_api import sync_playwright, expect
from tests.browser_v12 import fixture


def drag(page, field, dy):
    chart = page.locator("#priceChart")
    chart.scroll_into_view_if_needed()
    box = chart.bounding_box()
    y = page.evaluate(
        """field=>{const vals=planner.windowBars(state.series).flatMap(b=>['upper','middle','lower','sma','high','low'].map(k=>b[k]).filter(Number.isFinite));const [lo,hi]=planner.viewport([Math.min(...vals),Math.max(...vals)]);return 5+(hi-document.getElementById(field).value)/(hi-lo)*(document.querySelector('#priceChart').clientHeight-12)}""",
        field,
    )
    before = page.input_value("#" + field)
    x = box["x"] + 100
    page.mouse.move(x, box["y"] + y)
    page.mouse.down()
    page.mouse.move(x, box["y"] + y + dy, steps=5)
    assert page.input_value("#" + field) != before, field
    verify(page)  # while pointer is still down, not on release
    page.mouse.up()
    expect(page.locator("#confirmTrade")).to_be_disabled()


def verify(page):
    v = lambda k: float(page.input_value("#" + k))
    d = 1 if page.input_value("#draftSide") == "LONG" else -1
    e, s, t = v("draftEntry"), v("draftStop"), v("draftTarget")
    g = d * (t - e)
    loss = d * (e - s)
    f = 0.0005
    w = 0.001 if page.input_value("#orderType") == "MARKET" else 0
    worst = e * (1 + d * w)
    risk = abs(worst - s) + f * (worst + s)
    q = (
        floor(
            1e6
            * min(
                1000 * v("allocation") / 100 * v("leverage") / (e * (1 + w)), 40 / risk
            )
        )
        / 1e6
    )
    assert q * risk <= 40 and q * e * (1 + w) <= 1000 * v("allocation") / 100 * v(
        "leverage"
    )
    usd = lambda n: f"${n:,.2f}"
    pair = lambda n: f"{usd(n)} · {n / 10:.2f}%"
    reward = g - f * (e + t)
    out = page.locator(".chart-summary [data-stat]").evaluate_all(
        "(els)=>Object.fromEntries(els.map(n=>[n.dataset.stat,n.textContent]))"
    )
    for k, val in dict(
        gross=f"{g / loss:.2f}R",
        net=f"{reward / (loss + f * (e + s)):.2f}R",
        qty=f"{q:.6f} ETH",
        margin=usd(q * e / v("leverage")),
        reward=pair(reward * q),
        risk=pair(risk * q),
    ).items():
        assert out[k] == val, (k, out[k], val)
    return out


def run(browser):
    with fixture() as (case, url):
        p = browser.new_page(viewport={"width": 1280, "height": 800})
        errors = []
        p.on("pageerror", lambda e: errors.append(str(e)))
        p.goto(url + "/dashboard/login")
        p.get_by_label("Access token").fill(case.operator)
        p.get_by_role("button", name="Sign in").click()
        p.wait_for_selector("#status.good")
        expect(p.get_by_role("heading", name="Sophia Trade Console")).to_be_visible()
        for side, d in [("LONG", 1), ("SHORT", -1)]:
            p.select_option("#draftSide", side)
            p.select_option("#exitMode", "BB_TRAIL")
            for mode in ("band", "ratio", "price"):
                p.click("#resetDraft")
                p.select_option("#draftMode", mode)
                if mode == "price":
                    p.fill("#draftTarget", str(1680 + d * 40))
                for field, dy in [
                    ("draftEntry", 3 * d),
                    ("draftStop", -4 * d),
                    ("draftTarget", -6 * d),
                ]:
                    p.click("#previewDraft")
                    expect(p.locator("#confirmTrade")).to_be_enabled()
                    drag(p, field, dy)
                assert (
                    p.input_value("#draftMode") == "price"
                    and p.input_value("#exitMode") == "BB_TRAIL"
                )
                expect(p.locator(".chart-summary")).to_contain_text(
                    "Custom price · BB trailing: reference only"
                )
        p.select_option("#exitMode", "FIXED")
        p.select_option("#orderType", "MARKET")
        p.select_option("#draftMode", "ratio")
        p.fill("#draftRR", "1.7")
        verify(p)
        for lev in (1, 2, 3):
            p.select_option("#leverage", str(lev))
            for alloc in (5, 100):
                p.locator("#allocation").fill(str(alloc))
                verify(p)
        p.select_option("#draftMode", "price")
        p.fill("#draftTarget", "1620")
        before = verify(p)
        p.click("#previewDraft")
        expect(p.locator("#confirmTrade")).to_be_enabled()
        case.p.state["state"] = "FEED_STALE"
        p.evaluate("refresh()")
        expect(p.locator("#confirmTrade")).to_be_disabled()
        expect(p.locator("#previewDraft")).to_be_disabled()
        expect(p.locator(".chart-summary")).to_contain_text("last snapshot")
        drag(p, "draftTarget", 5)
        assert verify(p)["net"] != before["net"]
        assert p.input_value("#exitMode") == "FIXED"
        p.route("**/dashboard/state", lambda r: r.abort())
        p.evaluate("refresh()")
        expect(p.locator("#warning")).to_contain_text("refresh failed")
        drag(p, "draftStop", 3)
        p.unroute("**/dashboard/state")
        case.p.state["state"] = "RUNNING"
        p.evaluate("refresh()")
        expect(p.locator("#previewDraft")).to_be_enabled()
        expect(p.locator("#confirmTrade")).to_be_disabled()
        p.click("#previewDraft")
        expect(p.locator("#confirmTrade")).to_be_enabled()
        p.set_viewport_size({"width": 390, "height": 844})
        expect(p.locator(".console-summary")).to_be_visible()
        drag(p, "draftStop", 3)
        assert p.evaluate("document.documentElement.scrollWidth<=innerWidth")
        assert not errors and not case.e.events()
        print(
            "PASS: 18 long/short × target mode × entry/SL/target drags, during-drag financials, 3 leverages × 2 allocations, stale feed, failed refresh, recovered review, mobile pointer drag. Zero paper events."
        )
        p.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=os.getenv("CHROMIUM_BINARY"), args=["--no-sandbox"]
        )
        run(browser)
        browser.close()
