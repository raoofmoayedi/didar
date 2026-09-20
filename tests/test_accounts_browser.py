"""Opt-in member account flows with synthetic users in a temporary test database."""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.db import connections
from django.urls import reverse
from django.utils import timezone

from catalog.models import Category, SiteSuggestion, Source

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(os.getenv("RUN_BROWSER_TESTS") != "1", reason="Opt-in browser suite"),
]

OLD_PASSWORD = "Isolated!MemberSignup7349"
NEW_PASSWORD = "Changed!PrivateMember9624"


@pytest.fixture
def member_browser_catalog(transactional_db):
    category = Category.objects.create(slug="phone", name="موبایل")
    other = get_user_model().objects.create_user("other-private-member")
    SiteSuggestion.objects.create(
        name="پیشنهاد خصوصی کاربر دیگر",
        url="https://synthetic-other-member.ir/mobile/",
        origin="https://synthetic-other-member.ir",
        domain_key="synthetic-other-member.ir",
        category=category,
        submitted_by=other,
        status="rejected",
        reviewed_at=timezone.now(),
        review_note="PRIVATE_INTERNAL_REVIEW_NOTE",
    )
    return {"category": category}


@pytest.fixture
def member_browser(member_browser_catalog):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True)
        yield browser
        browser.close()


def expect():
    from playwright.sync_api import expect as playwright_expect

    return playwright_expect


def member_state(username):
    """Read test data outside Playwright's synchronous wrapper event loop."""

    def read():
        try:
            account = get_user_model().objects.get(username=username)
            return {
                "id": account.pk,
                "is_staff": account.is_staff,
                "is_superuser": account.is_superuser,
                "email": account.email,
                "accepts_old_password": account.check_password(OLD_PASSWORD),
                "accepts_new_password": account.check_password(NEW_PASSWORD),
                "proposals": list(
                    account.site_suggestions.values("domain_key", "status", "source_id")
                ),
                "source_count": Source.objects.count(),
            }
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as worker:
        return worker.submit(read).result()


def fits_viewport(page):
    page.evaluate("() => document.fonts.ready")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")


def screenshot(page, name):
    output = os.getenv("ACCOUNTS_SCREENSHOT_DIR")
    if output:
        directory = Path(output)
        directory.mkdir(parents=True, exist_ok=True)
        page.evaluate("() => document.fonts.ready")
        previous_scroll = page.evaluate("window.scrollY")
        page.evaluate("window.scrollTo({top:0,behavior:'instant'})")
        page.screenshot(path=str(directory / (name + ".png")), full_page=True)
        page.evaluate("top => window.scrollTo({top,behavior:'instant'})", previous_scroll)


def submit(form):
    # Native keyboard submission also works when application JavaScript is disabled.
    form.locator('button[type="submit"]').press("Enter")


def logout(page, live_server):
    submit(page.locator(f'.site-header form[action="{reverse("logout")}"]'))
    expect()(page).to_have_url(live_server.url + reverse("home"))


def login(page, live_server, username, password):
    page.goto(live_server.url + reverse("login"))
    form = page.locator(".login-page form")
    form.locator('[name="username"]').fill(username)
    form.locator('[name="password"]').fill(password)
    submit(form)


@pytest.mark.parametrize(("width", "javascript"), [(320, True), (1440, False)])
def test_member_registration_proposal_login_and_password_change(
    member_browser, member_browser_catalog, live_server, width, javascript
):
    context = member_browser.new_context(
        viewport={"width": width, "height": 900},
        locale="fa-IR",
        java_script_enabled=javascript,
        reduced_motion="reduce",
    )
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    username = f"synthetic-member-{width}"
    domain = f"synthetic-member-shop-{width}.ir"
    proposal_name = "فروشگاه پیشنهادی حساب آزمایشی"
    try:
        page.goto(live_server.url + reverse("login"))
        fits_viewport(page)
        screenshot(page, f"login-{width}")
        page.locator(f'.login-page a[href="{reverse("signup")}"]').click()
        form = page.locator("#signup-form")
        form.locator('[name="username"]').fill(username)
        form.locator('[name="password1"]').fill(OLD_PASSWORD)
        form.locator('[name="password2"]').fill(OLD_PASSWORD)
        fits_viewport(page)
        screenshot(page, f"signup-{width}")
        submit(form)
        expect()(page).to_have_url(live_server.url + reverse("account"))
        account = page.locator("#account-page")
        expect()(account).to_contain_text(username)
        expect()(account).not_to_contain_text("پیشنهاد خصوصی کاربر دیگر")
        expect()(account).not_to_contain_text("PRIVATE_INTERNAL_REVIEW_NOTE")
        state = member_state(username)
        assert not state["is_staff"] and not state["is_superuser"]
        assert state["email"] == "" and state["accepts_old_password"]
        fits_viewport(page)

        account.locator(f'a[href="{reverse("site_suggest")}"]').first.click()
        proposal_form = page.locator("#suggestion-form")
        proposal_form.locator('[name="name"]').fill(proposal_name)
        proposal_form.locator('[name="url"]').fill(f"https://{domain}/mobile/")
        proposal_form.locator('[name="category"]').select_option(
            str(member_browser_catalog["category"].pk)
        )
        submit(proposal_form)
        expect()(page).to_have_url(live_server.url + reverse("site_suggestion_received"))
        page.locator(f'.site-header a[href="{reverse("account")}"]').click()
        expect()(account.locator(".account-suggestions")).to_contain_text(proposal_name)
        expect()(account.locator(".account-suggestions")).to_contain_text("در انتظار بررسی")
        state = member_state(username)
        assert state["proposals"] == [
            {"domain_key": domain, "status": "pending", "source_id": None}
        ]
        assert state["source_count"] == 0
        fits_viewport(page)
        screenshot(page, f"account-with-proposal-{width}")

        logout(page, live_server)
        login(page, live_server, username, OLD_PASSWORD)
        expect()(page).to_have_url(live_server.url + reverse("account"))
        account.locator(f'a[href="{reverse("password_change")}"]').click()
        change_form = page.locator("#password-change-form")
        change_form.locator('[name="old_password"]').fill(OLD_PASSWORD)
        change_form.locator('[name="new_password1"]').fill(NEW_PASSWORD)
        change_form.locator('[name="new_password2"]').fill(NEW_PASSWORD)
        fits_viewport(page)
        screenshot(page, f"password-change-{width}")
        submit(change_form)
        expect()(page).to_have_url(live_server.url + reverse("password_change_done"))
        expect()(page.locator(f'.site-header a[href="{reverse("account")}"]')).to_be_visible()
        state = member_state(username)
        assert state["accepts_new_password"] and not state["accepts_old_password"]
        fits_viewport(page)

        logout(page, live_server)
        login(page, live_server, username, OLD_PASSWORD)
        expect()(page.locator('#login-errors[role="alert"]')).to_be_visible()
        expect()(page.locator('.login-page [name="password"]')).to_have_value("")
        expect()(page.locator('.login-page [name="username"]')).to_have_value(username)
        page.locator('.login-page [name="password"]').fill(NEW_PASSWORD)
        submit(page.locator(".login-page form"))
        expect()(page).to_have_url(live_server.url + reverse("account"))
        expect()(account.locator(".account-suggestions")).to_contain_text(proposal_name)
        assert errors == []
    finally:
        context.close()
