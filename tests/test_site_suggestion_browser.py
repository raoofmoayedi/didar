"""Opt-in onboarding browser checks against an isolated synthetic test database."""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.db import connections
from django.urls import reverse

from catalog.models import Category, CrawlRun, SiteSuggestion, Source

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(os.getenv("RUN_BROWSER_TESTS") != "1", reason="Opt-in browser suite"),
]


@pytest.fixture
def onboarding_catalog(transactional_db):
    category = Category.objects.create(slug="phone", name="موبایل")
    user = get_user_model().objects.create_superuser(
        "onboarding-browser-admin", password="synthetic-onboarding-browser-password"
    )
    pending = SiteSuggestion.objects.create(
        name="پیشنهاد ساختگی برای رد بدون جاوااسکریپت",
        url="https://synthetic-rejected-shop.ir/mobile/",
        origin="https://synthetic-rejected-shop.ir",
        domain_key="synthetic-rejected-shop.ir",
        category=category,
        notes="این پیشنهاد صرفاً داده آزمون است.",
    )
    return {"category": category, "user": user, "pending": pending}


@pytest.fixture
def onboarding_browser(onboarding_catalog):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True)
        yield browser
        browser.close()


def expect():
    from playwright.sync_api import expect as playwright_expect

    return playwright_expect


def snapshot_state(domain):
    def read():
        try:
            suggestion = SiteSuggestion.objects.select_related("source").get(domain_key=domain)
            return {
                "pk": suggestion.pk,
                "status": suggestion.status,
                "source_id": suggestion.source_id,
                "source_enabled": suggestion.source.enabled if suggestion.source_id else False,
                "reviewed_by": suggestion.reviewed_by_id,
                "review_note": suggestion.review_note,
                "sources": Source.objects.count(),
                "runs": CrawlRun.objects.count(),
            }
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as worker:
        return worker.submit(read).result()


def login(page, live_server, catalog):
    page.goto(live_server.url + reverse("login"))
    page.locator('.login-page [name="username"]').fill(catalog["user"].username)
    page.locator('.login-page [name="password"]').fill("synthetic-onboarding-browser-password")
    page.locator('.login-page button[type="submit"]').click()
    expect()(page).to_have_url(live_server.url + reverse("operations"))


def fits_viewport(page):
    page.evaluate("() => document.fonts.ready")
    geometry = page.evaluate(
        """() => ({
            viewport: innerWidth,
            documentWidth: document.documentElement.scrollWidth,
            overflowing: [...document.querySelectorAll('body *')]
                .filter(element => {
                    if (element.closest('.nav-scroll, .table-scroll')) return false;
                    const bounds = element.getBoundingClientRect();
                    return bounds.width && (bounds.left < -1 || bounds.right > innerWidth + 1);
                })
                .slice(0, 15)
                .map(element => {
                    const bounds = element.getBoundingClientRect();
                    const style = getComputedStyle(element);
                    return {
                        tag: element.tagName, id: element.id,
                        classes: element.getAttribute('class'),
                        left: bounds.left, right: bounds.right, width: bounds.width,
                        minWidth: style.minWidth, gridColumns: style.gridTemplateColumns
                    };
                })
        })"""
    )
    assert geometry["documentWidth"] <= geometry["viewport"] + 1, geometry


def screenshot(page, name):
    output = os.getenv("ONBOARDING_SCREENSHOT_DIR")
    if output:
        directory = Path(output)
        directory.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(directory / (name + ".png")), full_page=True)


@pytest.mark.parametrize("width", [320, 1440])
def test_visitor_suggests_site_then_admin_approves_without_eager_crawling(
    onboarding_browser, onboarding_catalog, live_server, width
):
    context = onboarding_browser.new_context(
        viewport={"width": width, "height": 900}, locale="fa-IR"
    )
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        page.goto(live_server.url + reverse("home"))
        page.locator(f'a[href="{reverse("site_suggest")}"]').first.click()
        form = page.locator("#suggestion-form")
        form.locator('[name="name"]').fill("فروشگاه ساختگی مرورگر")
        form.locator('[name="url"]').fill("https://synthetic-browser-shop.ir/mobile/")
        form.locator('[name="category"]').select_option(str(onboarding_catalog["category"].pk))
        form.locator('[name="notes"]').fill("داده آزمون؛ این آدرس نباید هنگام ثبت دریافت شود.")
        fits_viewport(page)
        screenshot(page, f"public-suggestion-{width}")
        form.locator('button[type="submit"]').click()
        expect()(page).to_have_url(live_server.url + reverse("site_suggestion_received"))
        state = snapshot_state("synthetic-browser-shop.ir")
        assert state["status"] == "pending" and state["source_id"] is None
        assert state["sources"] == 0 and state["runs"] == 0
        fits_viewport(page)

        login(page, live_server, onboarding_catalog)
        page.locator(f'a[href="{reverse("site_suggestions")}"]').first.click()
        detail = reverse("site_suggestion_detail", args=[state["pk"]])
        page.locator(f'a[href="{detail}"]').first.click()
        form = page.locator("#suggestion-approval-form")
        form.locator('[name="entry_kind"]').select_option("product")
        form.locator('[name="entry_url"]').fill(
            "https://synthetic-browser-shop.ir/products/synthetic-phone/"
        )
        form.locator('[name="category"]').select_option(str(onboarding_catalog["category"].pk))
        form.locator('[name="adapter"]').select_option("jsonld")
        form.locator('[name="interval_minutes"]').fill("360")
        form.locator('[name="review_note"]').fill("تأیید ساختگی برای آزمون جریان مرورگر.")
        fits_viewport(page)
        screenshot(page, f"admin-approval-{width}")
        form.locator('button[type="submit"]').click()
        expect()(page.locator(".notice.success")).to_be_visible()
        state = snapshot_state("synthetic-browser-shop.ir")
        assert state["status"] == "approved" and state["source_enabled"]
        assert state["reviewed_by"] == onboarding_catalog["user"].pk
        assert state["sources"] == 1 and state["runs"] == 0
        fits_viewport(page)
        screenshot(page, f"approved-site-{width}")
        assert errors == []
    finally:
        context.close()


def test_admin_rejection_works_without_javascript(
    onboarding_browser, onboarding_catalog, live_server
):
    context = onboarding_browser.new_context(
        viewport={"width": 1440, "height": 900}, locale="fa-IR", java_script_enabled=False
    )
    page = context.new_page()
    try:
        login(page, live_server, onboarding_catalog)
        page.goto(
            live_server.url
            + reverse("site_suggestion_detail", args=[onboarding_catalog["pending"].pk])
        )
        form = page.locator("#suggestion-rejection-form")
        reason = "رد پیشنهاد ساختگی در آزمون مرورگر بدون جاوااسکریپت."
        form.locator('[name="reason"]').fill(reason)
        fits_viewport(page)
        # Keyboard submission also exercises the no-JavaScript form flow.
        form.locator('[name="reason"]').press("Tab")
        page.keyboard.press("Enter")
        expect()(page.locator(".notice.success")).to_be_visible()
        state = snapshot_state("synthetic-rejected-shop.ir")
        assert state["status"] == "rejected" and state["source_id"] is None
        assert state["review_note"] == reason
        assert state["reviewed_by"] == onboarding_catalog["user"].pk
        assert state["sources"] == 0 and state["runs"] == 0
        expect()(page.locator("#suggestion-approval-form")).to_have_count(0)
    finally:
        context.close()
