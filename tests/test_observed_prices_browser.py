"""Opt-in real browser coverage of unapproved source prices in an isolated DB."""

import os
from pathlib import Path

import pytest
from django.urls import reverse
from django.utils import timezone

from catalog.models import (
    BaseProduct,
    Category,
    Offer,
    ProductPage,
    ReviewTask,
    Source,
    SourceVariant,
    Store,
)
from web.templatetags.market import money

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(os.getenv("RUN_BROWSER_TESTS") != "1", reason="Opt-in browser suite"),
]


@pytest.fixture
def observed_browser_catalog(transactional_db, settings):
    settings.CATALOG_DEMO_ENABLED = False
    category = Category.objects.create(slug="phone", name="موبایل")
    store = Store.objects.create(name="فروشگاه آزمون قیمت", slug="observed-browser-store")
    source = Source.objects.create(
        store=store, key="observed-browser-source", base_url="https://browser-price.example"
    )
    attributes = {"storage_gb": 128, "ram_gb": 8, "package": "standard"}
    product = BaseProduct.objects.create(
        category=category,
        title="گوشی آزمون قیمت ثبت‌شده",
        brand="Synthetic",
        model="Observed",
        attributes=attributes,
        identity_key="observed-browser-product",
    )
    page = ProductPage.objects.create(
        source=source, external_id="product", url=source.base_url + "/product"
    )
    SourceVariant.objects.create(
        page=page,
        external_id="variant",
        revision=1,
        category=category,
        title=product.title,
        brand=product.brand,
        model=product.model,
        attributes=attributes,
        identity_hash=product.identity_key,
        product=product,
        is_current=False,
        status="matched",
    )
    current = SourceVariant.objects.create(
        page=page,
        external_id="variant",
        revision=2,
        category=category,
        title=product.title,
        brand=product.brand,
        model=product.model,
        attributes={"storage_gb": 128, "ram_gb": 8},
        identity_hash="observed-browser-replacement",
        status="unmatched",
    )
    offer = Offer.objects.create(
        variant=current,
        seller=store,
        price_toman=21_345_678,
        availability="in_stock",
        registration="unknown",
        color="مشکی",
        last_seen_at=timezone.now(),
    )
    assert not ReviewTask.objects.exists()
    return {
        "variant_id": current.pk,
        "amount": money(offer.price_toman),
        "routes": [
            ("category", reverse("category", args=[category.slug]), ".product-card .card-price"),
            ("product", reverse("product", args=[product.pk]), ".detail-price"),
            ("store", reverse("store", args=[store.slug]), "#source-offers"),
            ("offer", reverse("offer", args=[offer.pk]), ".seller-offer-amount"),
        ],
    }


@pytest.fixture
def observed_browser(observed_browser_catalog):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True)
        yield browser
        browser.close()
    current = SourceVariant.objects.get(pk=observed_browser_catalog["variant_id"])
    assert current.product_id is None and not current.human_verified
    assert not ReviewTask.objects.exists()


@pytest.mark.parametrize("width", [320, 1440])
def test_unapproved_observation_is_visible_across_public_pages_without_overflow(
    observed_browser, observed_browser_catalog, live_server, width
):
    from playwright.sync_api import expect

    context = observed_browser.new_context(viewport={"width": width, "height": 900}, locale="fa-IR")
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    context.route(
        "**/*",
        lambda route: (
            route.continue_() if route.request.url.startswith(live_server.url) else route.abort()
        ),
    )
    try:
        for name, url, selector in observed_browser_catalog["routes"]:
            response = page.goto(live_server.url + url)
            assert response.status == 200
            expect(page.locator(selector).first).to_contain_text(observed_browser_catalog["amount"])
            if name in {"category", "store"}:
                # Listing cards intentionally omit the detailed status badge.
                expect(page.locator(".product-card .observed-price-status")).to_have_count(0)
            else:
                expect(page.locator(".observed-price-status").first).to_contain_text(
                    "تطبیق مشخصات بررسی نشده"
                )
            page.evaluate("() => document.fonts.ready")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), (
                name
            )
            output = os.getenv("OBSERVED_PRICE_SCREENSHOT_DIR")
            if output:
                directory = Path(output)
                directory.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(directory / f"{name}-{width}.png"), full_page=True)
        assert errors == []
    finally:
        context.close()
