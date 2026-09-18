"""Local UI smoke against actual retailer images; no merchant checkout actions."""

import json
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "data" / "screenshots"
OUTPUT.mkdir(parents=True, exist_ok=True)


def main():
    results = []
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True)
        for width in (1440, 390):
            page = browser.new_page(viewport={"width": width, "height": 900}, locale="fa-IR")
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            for name, path in [("home", "/"), ("a56", "/product/21/?registration=any")]:
                page.goto("http://127.0.0.1:8000" + path, wait_until="networkidle", timeout=60000)
                photos = page.locator(".product-photo")
                for photo in photos.all():
                    if photo.is_visible():
                        photo.scroll_into_view_if_needed()
                page.wait_for_function(
                    "Array.from(document.querySelectorAll('.product-photo')).every(i => i.complete)",
                    timeout=30000,
                )
                loaded = photos.evaluate_all("xs => xs.filter(i => i.naturalWidth > 0).length")
                assert loaded > 0, "No actual source image loaded"
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                if name == "a56":
                    assert (
                        page.locator(".offer-table .store-name")
                        .get_by_text("فرنا", exact=True)
                        .count()
                        or page.locator(".offer-table").get_by_text("فرنا", exact=True).count()
                    )
                    assert page.locator(".offer-table").get_by_text("تکنولایف", exact=True).count()
                page.evaluate("scrollTo(0,0)")
                page.screenshot(path=str(OUTPUT / f"live-{name}-{width}.png"), full_page=True)
                results.append(
                    {
                        "page": name,
                        "width": width,
                        "photos": photos.count(),
                        "loaded": loaded,
                        "javascript_errors": len(errors),
                    }
                )
                assert errors == []
            page.close()
        browser.close()
    (ROOT / "data" / "live-browser.json").write_text(
        json.dumps(results, indent=2), encoding="utf-8"
    )
    print(json.dumps(results))


if __name__ == "__main__":
    main()
