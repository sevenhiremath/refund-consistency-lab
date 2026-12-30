"""Use the demo store in a real browser, on a computer and a phone size.

    python -m uvicorn app.main:app --port 8031
    python tools/browser_check.py

BASE_URL points it somewhere else. SHOTS_DIR also saves pictures. BROWSER_CHANNEL can be
msedge, chrome, or empty for bundled Chromium.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from playwright.sync_api import Page, expect, sync_playwright

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8031")
SHOTS = os.environ.get("SHOTS_DIR", "")
SIZES = {"computer": (1440, 900), "phone": (390, 844)}
results: list[bool] = []


def check(name: str, good: bool, detail: object = "") -> None:
    results.append(bool(good))
    print("%s %s%s" % ("PASS" if good else "FAIL", name, "" if good else " :: %s" % detail))


def look(page: Page, size: str, name: str) -> None:
    """Nothing may stick out sideways, and nothing may move while nobody touches it."""
    page.wait_for_timeout(350)
    wide = page.evaluate("document.documentElement.scrollWidth - innerWidth")
    moving = page.evaluate("document.getAnimations().length")
    check("%s: %s fits and is still" % (size, name), wide <= 0 and moving == 0, (wide, moving))
    if SHOTS:
        page.screenshot(path=str(Path(SHOTS) / ("%s-%s.png" % (size, name))))


def walk(page: Page, size: str) -> None:
    page.goto(BASE)
    look(page, size, "front")
    page.locator("[data-tab=paid]").click()
    check(size + ": the front page tabs work", page.locator(".row:visible").count() == 4)
    page.locator("[data-tab=all]").click()
    page.locator(".row", has_text="Fatima Shaikh").click()
    expect(page.locator("h1")).to_have_text("₹2,250 to Fatima Shaikh")
    check(size + ": a front page refund opens in the demo", True)
    page.goto(BASE + "/sample")
    look(page, size, "customer")

    page.goto(BASE)
    page.locator(".hero button").click()
    expect(page.locator("h1")).to_have_text("2 refunds need you")
    look(page, size, "desk")
    page.locator("[data-tab=paid]").click()
    check(size + ": a tab shows only its refunds", page.locator(".row:visible").count() == 4)
    page.locator("[data-tab=all]").click()

    page.locator("[data-open]").click()
    look(page, size, "send")
    page.fill("#amt", "99999")
    page.locator("#go").click()
    check(size + ": too much is refused at once", page.locator("#problem").is_visible())
    page.fill("#amt", "299")
    check(size + ": the button says the amount", page.locator("#go").inner_text() == "Send ₹299")
    page.locator("#go").dblclick()
    expect(page.locator(".row")).to_have_count(10)
    check(size + ": a double click sent one refund", True)
    expect(page.locator(".row").first).to_contain_text("Paid", timeout=20_000)
    check(size + ": it turned to paid without a reload", True)

    page.get_by_role("link", name="Check it").first.click()
    look(page, size, "question")
    page.get_by_text("No, it didn't").click()
    check(size + ": the picture follows the answer", page.locator(".ask .ch.no").is_visible())
    page.fill("#how", "Bank statement")
    page.get_by_role("button", name="Save answer").click()
    page.get_by_role("button", name="Send it again").click()
    expect(page.locator(".tag")).to_have_text("On the way")
    look(page, size, "on the way")
    expect(page.locator(".tag")).to_have_text("Paid", timeout=20_000)
    page.get_by_role("link", name="See it").click()
    expect(page.locator("h1")).to_have_text("Your refund has been paid")
    look(page, size, "customer paid")

    page.go_back()
    page.get_by_role("link", name="All refunds").click()
    expect(page.locator("h1")).to_have_text("1 refund needs you")
    page.goto(BASE + "/desk/orders/new")
    look(page, size, "order")


def without_script(page: Page) -> None:
    page.goto(BASE)
    page.locator(".hero button").click()
    page.locator("[data-open]").click()
    page.fill("#amt", "299")
    page.locator("#go").click()
    expect(page.locator(".row")).to_have_count(10)
    check("without JavaScript a refund can still be sent", True)


def main() -> int:
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel=os.environ.get("BROWSER_CHANNEL", "msedge") or None
        )
        for size, (width, height) in SIZES.items():
            page = browser.new_context(viewport={"width": width, "height": height}).new_page()
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            walk(page, size)
            check(size + ": no script errors", not errors, errors[:2])
        without_script(browser.new_context(java_script_enabled=False).new_page())
        browser.close()
    print("%d of %d passed" % (sum(results), len(results)))
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
