"""Opt-in browser regressions: RUN_BROWSER_TESTS=1 pytest tests/test_browser.py.

Install Playwright and its Chromium browser separately; neither is required by
the application or the default unit-test suite. Uses only a temporary test DB.
"""

import os
from io import BytesIO
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from catalog.models import (
    CatalogProduct,
    Category,
    Offer,
    RetailerProductPage,
    RetailerVariant,
    Source,
    Store,
)

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(os.getenv("RUN_BROWSER_TESTS") != "1", reason="Opt-in browser suite"),
]


@pytest.fixture
def browser(browser_catalog):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True)
        yield browser
        browser.close()


@pytest.fixture
def browser_page(browser):
    context = browser.new_context(viewport={"width": 1365, "height": 900}, locale="fa-IR")
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    yield page
    context.close()
    assert errors == []


@pytest.fixture
def browser_catalog(transactional_db, settings):
    settings.CATALOG_DEMO_ENABLED = True
    phone = Category.objects.create(slug="phone", name="موبایل", order=0)
    laptop = Category.objects.create(slug="laptop", name="لپ‌تاپ", order=1)
    store = Store.objects.create(name="فروشگاه نمونه", slug="browser-store", is_demo=True)
    source = Source.objects.create(
        store=store, key="browser-source", base_url="https://browser.example", adapter="inline"
    )
    products = []
    for index, capacity in enumerate([128, 256, 512, 1024, 2048]):
        attrs = {"storage_gb": capacity, "ram_gb": 8, "network": "5g", "package": "standard"}
        product = CatalogProduct.objects.create(
            category=phone,
            title=f"گوشی نمونه {index + 1}",
            brand="DEMO",
            model=f"P{index + 1}",
            attributes=attrs,
            identity_key=f"browser-phone-{index}",
            is_demo=True,
        )
        page = RetailerProductPage.objects.create(
            source=source, external_id=str(index), url=f"https://browser.example/p{index}"
        )
        variant = RetailerVariant.objects.create(
            page=page,
            external_id=str(index),
            category=phone,
            title=product.title,
            brand=product.brand,
            model=product.model,
            attributes=attrs,
            identity_hash=product.identity_key,
            product=product,
            status="matched",
        )
        Offer.objects.create(
            variant=variant,
            seller=store,
            price_toman=10_000_000 + index * 1_000_000,
            registration="registered",
            color="مشکی",
        )
        products.append(product)
    other = CatalogProduct.objects.create(
        category=laptop,
        title="لپ‌تاپ نمونه",
        brand="DEMO",
        model="L1",
        attributes={"package": "standard"},
        identity_key="browser-laptop",
        is_demo=True,
    )
    user = get_user_model().objects.create_user(
        "browser-operator", password="browser-test-password", is_staff=True
    )
    return {"products": products, "other": other, "username": user.username}


def expect():
    from playwright.sync_api import expect as playwright_expect

    return playwright_expect


def test_compare_selection_survives_navigation_and_limits_category_count(
    browser_page, live_server, browser_catalog
):
    page = browser_page
    products = browser_catalog["products"]
    page.goto(live_server.url + reverse("category", args=["phone"]))
    for product in products[:4]:
        page.locator(f'.compare-checkbox[data-id="{product.pk}"]').check()
    fifth = page.locator(f'.compare-checkbox[data-id="{products[4].pk}"]')
    fifth.click()
    expect()(fifth).not_to_be_checked()
    assert len(page.evaluate('JSON.parse(localStorage.getItem("didar-compare-v1"))')) == 4
    for product in products[1:4]:
        page.locator(f'.compare-checkbox[data-id="{product.pk}"]').uncheck()
    page.goto(live_server.url + reverse("product", args=[browser_catalog["other"].pk]))
    other_box = page.locator(f'.compare-checkbox[data-id="{browser_catalog["other"].pk}"]')
    other_box.click()
    expect()(other_box).not_to_be_checked()
    page.go_back()
    expect()(page.locator(f'.compare-checkbox[data-id="{products[0].pk}"]')).to_be_checked()
    page.locator(f'.compare-checkbox[data-id="{products[1].pk}"]').check()
    page.locator("#compare-link").click()
    expect()(page.locator(".comparison-table")).to_be_visible()
    assert "ids=" in page.url
    page.locator("#compare-clear").click()
    expect()(page.locator("#compare-tray")).to_be_hidden()


def test_compare_repairs_corrupt_storage_and_differences_toggle(
    browser_page, live_server, browser_catalog
):
    page = browser_page
    products = browser_catalog["products"]
    page.goto(live_server.url + reverse("search"))
    page.evaluate(
        "items => localStorage.setItem('didar-compare-v1', JSON.stringify(items))",
        [
            {"id": "0", "category": "phone", "title": "invalid"},
            {"id": str(products[0].pk), "category": "phone", "title": products[0].title},
            {"id": str(products[0].pk), "category": "phone", "title": "duplicate"},
            {"id": str(browser_catalog["other"].pk), "category": "laptop", "title": "mixed"},
            {"id": str(products[1].pk), "category": "phone", "title": products[1].title},
            {"id": "999999999999999999999999", "category": "phone", "title": "overflow"},
        ],
    )
    page.reload()
    stored = page.evaluate('JSON.parse(localStorage.getItem("didar-compare-v1"))')
    assert [entry["id"] for entry in stored] == [str(products[0].pk), str(products[1].pk)]
    page.locator("#compare-link").click()
    same_row = page.locator(".spec-comparison.is-same").first
    different_row = page.locator(".spec-comparison.is-different").first
    expect()(same_row).to_be_visible()
    page.locator("#differences-only").check()
    expect()(same_row).to_be_hidden()
    expect()(different_row).to_be_visible()
    page.locator("#differences-only").uncheck()
    expect()(same_row).to_be_visible()


def test_mobile_filters_expand_accessibly_and_reopen_on_desktop(
    browser_page, live_server, browser_catalog
):
    page = browser_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(live_server.url + reverse("search"))
    button = page.locator("#filters-toggle")
    panel = page.locator("#search-filters")
    expect()(button).to_be_visible()
    expect()(panel).to_be_hidden()
    expect()(button).to_have_attribute("aria-expanded", "false")
    button.click()
    expect()(panel).to_be_visible()
    expect()(button).to_have_attribute("aria-expanded", "true")
    page.set_viewport_size({"width": 1365, "height": 900})
    expect()(panel).to_be_visible()
    expect()(button).to_be_hidden()


def test_report_form_submits_csrf_and_staff_login_logout_work(
    browser_page, live_server, browser_catalog
):
    page = browser_page
    product = browser_catalog["products"][0]
    page.goto(live_server.url + reverse("product", args=[product.pk]))
    page.locator("#report details summary").click()
    page.locator('#report textarea[name="message"]').fill("اطلاعات این پیشنهاد نیازمند بررسی است.")
    page.locator('#report button[type="submit"]').click()
    expect()(page.locator(".notice.success")).to_be_visible()
    page.goto(live_server.url + reverse("login"))
    page.locator('[name="username"]').fill(browser_catalog["username"])
    page.locator('[name="password"]').fill("browser-test-password")
    page.locator('.login-page button[type="submit"]').click()
    expect()(page).to_have_url(live_server.url + reverse("operations"))
    expect()(page.locator("#reports")).to_contain_text("اطلاعات این پیشنهاد نیازمند بررسی است.")
    page.locator('form[action="/accounts/logout/"] button').click()
    expect()(page).to_have_url(live_server.url + reverse("home"))


@pytest.mark.parametrize("width", [320, 1440])
def test_staff_login_errors_and_public_logout_work_at_mobile_and_desktop_widths(
    browser_page, live_server, browser_catalog, width
):
    page = browser_page
    page.set_viewport_size({"width": width, "height": 900})
    screenshots = Path(__file__).resolve().parents[1] / ".runtime" / "auth-audit"
    screenshots.mkdir(parents=True, exist_ok=True)
    login_url = live_server.url + reverse("login")
    operations_url = live_server.url + reverse("operations")

    def assert_fits_viewport():
        page.evaluate("() => document.fonts.ready")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    page.goto(login_url)
    username = page.locator("#id_username")
    password = page.locator("#id_password")
    username.fill(browser_catalog["username"])
    password.fill("incorrect-test-password")
    page.locator('.login-page button[type="submit"]').click()
    alert = page.locator('#login-errors[role="alert"]')
    expect()(alert).to_be_visible()
    assert alert.locator("li").first.inner_text().strip()
    expect()(username).to_have_value(browser_catalog["username"])
    expect()(password).to_have_value("")
    expect()(username).to_have_attribute("aria-describedby", "login-errors")
    expect()(password).to_have_attribute("aria-describedby", "login-errors")
    assert_fits_viewport()
    page.screenshot(path=str(screenshots / f"login-error-{width}.png"), full_page=True)

    password.fill("browser-test-password")
    page.locator('.login-page button[type="submit"]').click()
    expect()(page).to_have_url(operations_url)
    page.goto(live_server.url + reverse("category", args=["phone"]))
    logout = page.locator(f'form[action="{reverse("logout")}"]')
    expect()(logout).to_have_count(1)
    expect()(page.locator(".site-header .header-logout button")).to_be_visible()
    assert_fits_viewport()
    # Document width alone misses actions colliding with the wordmark inside
    # the viewport. Staff navigation may wrap, but its controls must stay apart.
    header_boxes = page.locator(".site-header .header-row").evaluate(
        """row => ['.brand', '.header-search', '.header-actions'].map(selector => {
            const box = row.querySelector(selector).getBoundingClientRect();
            return {selector, left: box.left, right: box.right,
                top: box.top, bottom: box.bottom};
        })"""
    )
    for index, first in enumerate(header_boxes):
        for second in header_boxes[index + 1 :]:
            separated = (
                first["right"] <= second["left"] + 0.5
                or second["right"] <= first["left"] + 0.5
                or first["bottom"] <= second["top"] + 0.5
                or second["bottom"] <= first["top"] + 0.5
            )
            assert separated, {"width": width, "overlapping": [first, second]}
    page.locator(".site-header").screenshot(
        path=str(screenshots / f"authenticated-header-{width}.png")
    )

    page.goto(login_url)
    continuation = page.locator(f'.login-page a[href="{reverse("operations")}"]')
    expect()(continuation).to_be_visible()
    expect()(page.locator('.login-page input[name="password"]')).to_have_count(0)
    assert_fits_viewport()
    continuation.click()
    expect()(page).to_have_url(operations_url)
    page.goto(live_server.url + reverse("category", args=["phone"]))
    logout.locator("button").click()
    expect()(page).to_have_url(live_server.url + reverse("home"))
    expect()(page.locator(".header-logout")).to_have_count(0)
    page.goto(operations_url)
    expect()(page).to_have_url(login_url + "?next=" + reverse("operations"))


def test_local_font_and_product_art_load_without_failed_assets(
    browser_page, live_server, browser_catalog
):
    page = browser_page
    assets = []
    page.on(
        "response",
        lambda response: (
            assets.append((response.url, response.status)) if "/static/" in response.url else None
        ),
    )
    page.goto(live_server.url + reverse("home"))
    page.evaluate("() => document.fonts.ready")
    assert page.evaluate(
        "() => [...document.fonts].some(face => face.family === 'Vazirmatn' && face.status === 'loaded')"
    )
    assert "Vazirmatn" in page.locator("body").evaluate("node => getComputedStyle(node).fontFamily")
    page.wait_for_function(
        "() => [...document.querySelectorAll('.product-render use')].every(node => node.getBBox().width > 0)"
    )
    assert page.locator(".product-card").count() == 2
    assert any(url.endswith("/fonts/Vazirmatn.woff2") and status == 200 for url, status in assets)
    assert any(url.endswith("/images/products.svg") and status == 200 for url, status in assets)
    assert all(status < 400 for _, status in assets)


@pytest.mark.parametrize("broken", [False, True])
def test_product_photo_loads_or_falls_back_without_broken_image(
    photo_catalog, browser_page, live_server, broken
):
    from PIL import Image

    photo_url = "https://images.example.test/product.png"
    product = photo_catalog
    buffer = BytesIO()
    Image.new("RGB", (120, 180), (90, 120, 150)).save(buffer, format="PNG")
    page = browser_page
    page.route(
        photo_url,
        lambda route: route.fulfill(
            status=404 if broken else 200,
            content_type="text/plain" if broken else "image/png",
            body=b"missing" if broken else buffer.getvalue(),
        ),
    )
    for path in [reverse("search"), reverse("product", args=[product.pk])]:
        page.goto(live_server.url + path)
        photo = page.locator(".product-photo").first
        if not broken:
            photo.scroll_into_view_if_needed()
        if broken:
            expect()(photo).to_be_hidden()
            expect()(page.locator(".product-visual").filter(has=photo)).not_to_have_class(
                "has-photo"
            )
            expect()(photo.locator("..").locator(".product-render")).to_be_visible()
        else:
            expect()(photo).to_be_visible()
            page.wait_for_function(
                "() => document.querySelector('.product-photo').naturalWidth > 0"
            )
            expect()(photo.locator("..").locator(".product-render")).to_be_hidden()


@pytest.fixture
def photo_catalog(browser_catalog):
    # Seed before Playwright's sync wrapper starts its event loop.
    product = browser_catalog["products"][0]
    product.image_url = "https://images.example.test/product.png"
    product.save(update_fields=["image_url"])
    return product


@pytest.mark.parametrize("width", [320, 390, 768, 1440])
def test_responsive_pages_keep_document_within_viewport(
    browser_page, live_server, browser_catalog, width
):
    page = browser_page
    products = browser_catalog["products"]
    page.set_viewport_size({"width": width, "height": 900})
    paths = [
        reverse("home"),
        reverse("category", args=["phone"]),
        reverse("product", args=[products[0].pk]),
        reverse("compare") + f"?ids={products[0].pk},{products[1].pk}",
    ]
    for path in paths:
        response = page.goto(live_server.url + path)
        assert response.status == 200
        page.evaluate("() => document.fonts.ready")
        geometry = page.evaluate(
            "() => ({viewport: window.innerWidth, document: document.documentElement.scrollWidth})"
        )
        assert geometry["document"] <= geometry["viewport"], {"path": path, **geometry}
