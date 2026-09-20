"""Public suggestions and permission-protected onboarding, without retailer traffic."""

from unittest.mock import Mock

import pytest
from bs4 import BeautifulSoup
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from catalog.models import Category, CrawlRun, ProductPage, SiteSuggestion, Source, Store
from ingestion.tasks import crawl_due_sources

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def no_retailer_requests(monkeypatch):
    """A submitted URL must never cause DNS or HTTP in the request/approval path."""
    cache.clear()
    dns = Mock(side_effect=AssertionError("Onboarding must not resolve retailer hosts"))
    http = Mock(side_effect=AssertionError("Onboarding must not fetch retailer pages"))
    dispatch = Mock(side_effect=AssertionError("Approval must not eagerly dispatch crawling"))
    monkeypatch.setattr("socket.getaddrinfo", dns)
    monkeypatch.setattr("requests.sessions.Session.request", http)
    monkeypatch.setattr("ingestion.tasks.crawl_source_task.delay", dispatch)
    yield
    dns.assert_not_called()
    http.assert_not_called()
    dispatch.assert_not_called()
    cache.clear()


@pytest.fixture
def category():
    return Category.objects.create(slug="phone", name="موبایل")


@pytest.fixture
def reviewer():
    return get_user_model().objects.create_superuser(
        "site-reviewer", email="reviewer@example.com", password="synthetic-onboarding-password"
    )


@pytest.fixture
def suggestion(category):
    return SiteSuggestion.objects.create(
        name="فروشگاه ساختگی آزمون",
        url="https://synthetic-suggestion-shop.ir/mobile/",
        origin="https://synthetic-suggestion-shop.ir",
        domain_key="synthetic-suggestion-shop.ir",
        category=category,
        notes="پیشنهاد ساختگی برای آزمون؛ هیچ اتصال خارجی برقرار نمی‌شود.",
    )


def public_data(category=None, **overrides):
    return {
        "name": "فروشگاه ساختگی آزمون",
        "url": "https://synthetic-suggestion-shop.ir/mobile/",
        "category": category.pk if category else "",
        "notes": "این داده فقط برای آزمون پیشنهاد سایت است.",
        "website": "",
        **overrides,
    }


def approval_data(selected_category, **overrides):
    return {
        "entry_kind": "product",
        "entry_url": "https://synthetic-suggestion-shop.ir/products/test-phone/",
        "category": selected_category.pk,
        "adapter": "jsonld",
        "interval_minutes": 360,
        "currency": "",
        "max_pages": 10,
        "max_products": 100,
        "product_selector": "",
        "next_selector": "",
        "product_url_pattern": "",
        "review_note": "آزمون تأیید مدیر با تنظیمات محدود؛ بدون دریافت شبکه.",
        **overrides,
    }


def soup(response):
    return BeautifulSoup(response.content, "html.parser")


def test_public_suggestion_records_pending_without_creating_crawl_source(client, category):
    page = client.get(reverse("site_suggest"))
    assert page.status_code == 200
    form = soup(page).select_one("#suggestion-form")
    assert form and form.get("method", "").lower() == "post"
    assert form.select_one('[name="csrfmiddlewaretoken"]')
    response = client.post(reverse("site_suggest"), public_data(category))
    assert response.status_code == 302
    assert response.url == reverse("site_suggestion_received")
    item = SiteSuggestion.objects.get()
    assert item.status == "pending"
    assert item.category_id == category.pk
    assert item.submitted_by_id is None
    assert item.submitted_via == "public"
    assert item.reviewed_by_id is None and item.reviewed_at is None and item.source_id is None
    assert not Source.objects.exists() and not Store.objects.exists()
    assert not CrawlRun.objects.exists() and not ProductPage.objects.exists()
    receipt = client.get(response.url)
    assert receipt.status_code == 200
    assert item.notes not in receipt.content.decode()
    assert item.url not in receipt.content.decode()


def test_public_suggestion_accepts_missing_optional_category(client):
    response = client.post(reverse("site_suggest"), public_data())
    assert response.status_code == 302
    assert SiteSuggestion.objects.get().category_id is None


def test_public_payload_cannot_self_approve_or_choose_crawler_settings(client, category):
    response = client.post(
        reverse("site_suggest"),
        public_data(
            category,
            status="approved",
            submitted_via="admin",
            enabled="true",
            allow_private_hosts="true",
            adapter="inline",
            config='{"records": [{"title": "forged product"}]}',
        ),
    )
    assert response.status_code == 302
    item = SiteSuggestion.objects.get()
    assert item.status == "pending" and item.submitted_via == "public"
    assert item.source_id is None and item.reviewed_by_id is None
    assert not Source.objects.exists() and not ProductPage.objects.exists()


def test_public_suggestion_requires_csrf(category):
    client = Client(enforce_csrf_checks=True)
    assert client.post(reverse("site_suggest"), public_data(category)).status_code == 403
    assert not SiteSuggestion.objects.exists()
    page = client.get(reverse("site_suggest"))
    token = soup(page).select_one('#suggestion-form [name="csrfmiddlewaretoken"]')["value"]
    response = client.post(
        reverse("site_suggest"), {**public_data(category), "csrfmiddlewaretoken": token}
    )
    assert response.status_code == 302 and SiteSuggestion.objects.count() == 1


def test_duplicate_domain_does_not_replace_original_submission(client, suggestion):
    response = client.post(
        reverse("site_suggest"),
        public_data(name="جایگزین ساختگی", url="https://synthetic-suggestion-shop.ir/other/"),
    )
    assert response.status_code == 400
    assert soup(response).select_one('[role="alert"]')
    suggestion.refresh_from_db()
    assert SiteSuggestion.objects.count() == 1
    assert suggestion.name == "فروشگاه ساختگی آزمون"
    assert suggestion.status == "pending"


def test_honeypot_returns_generic_receipt_without_storing_suggestion(client):
    response = client.post(reverse("site_suggest"), public_data(website="spam.example"))
    assert response.status_code == 302
    assert response.url == reverse("site_suggestion_received")
    assert not SiteSuggestion.objects.exists() and not Source.objects.exists()


def test_invalid_submission_preserves_and_escapes_user_text(client):
    malicious_name = '<img src=x onerror="alert(1)">'
    malicious_note = "<script>window.injected=true</script>"
    response = client.post(
        reverse("site_suggest"),
        public_data(name=malicious_name, notes=malicious_note, url="not a website"),
    )
    assert response.status_code == 400
    page = soup(response)
    assert page.select_one('#suggestion-form [name="name"]')["value"] == malicious_name
    assert malicious_note in page.select_one('#suggestion-form [name="notes"]').get_text()
    assert not page.select("img[onerror]")
    assert not any("window.injected" in node.get_text() for node in page.select("script"))
    assert page.select_one('[role="alert"]')
    assert not SiteSuggestion.objects.exists()


@pytest.mark.parametrize("role", ["anonymous", "ordinary", "staff", "permitted", "superuser"])
def test_management_routes_require_staff_and_review_permission(client, suggestion, role):
    allowed = role in {"permitted", "superuser"}
    if role != "anonymous":
        user = get_user_model().objects.create_user(
            "onboarding-role-" + role,
            is_staff=role in {"staff", "permitted", "superuser"},
            is_superuser=role == "superuser",
        )
        if role in {"ordinary", "permitted"}:
            user.user_permissions.add(
                Permission.objects.get(
                    codename="review_sitesuggestion", content_type__app_label="catalog"
                )
            )
        client.force_login(user)
    routes = [
        ("get", "site_suggestions", []),
        ("get", "admin_add_site", []),
        ("get", "site_suggestion_detail", [suggestion.pk]),
        ("post", "approve_site", [suggestion.pk]),
        ("post", "reject_site", [suggestion.pk]),
    ]
    for method, route, arguments in routes:
        response = getattr(client, method)(reverse(route, args=arguments))
        expected = (
            (200 if method == "get" else 400) if allowed else (302 if role == "anonymous" else 403)
        )
        assert response.status_code == expected, (role, route, response.status_code)
        if allowed:
            assert "no-store" in response.headers.get("Cache-Control", "")
    suggestion.refresh_from_db()
    assert suggestion.status == "pending" and not Source.objects.exists()


def test_admin_can_add_pending_site_and_find_it_in_review_queue(client, reviewer, category):
    client.force_login(reviewer)
    response = client.post(reverse("admin_add_site"), public_data(category))
    item = SiteSuggestion.objects.get()
    assert response.status_code == 302
    assert response.url == reverse("site_suggestion_detail", args=[item.pk])
    assert item.submitted_by_id == reviewer.pk and item.submitted_via == "admin"
    assert item.status == "pending" and item.source_id is None
    queue = client.get(reverse("site_suggestions"))
    assert queue.status_code == 200
    assert soup(queue).select_one(f'a[href="{response.url}"]')
    assert not Source.objects.exists()


@pytest.mark.parametrize("action", ["approve_site", "reject_site"])
def test_review_decisions_require_post_and_csrf(reviewer, suggestion, action):
    client = Client(enforce_csrf_checks=True)
    client.force_login(reviewer)
    url = reverse(action, args=[suggestion.pk])
    assert client.get(url).status_code == 405
    assert client.post(url, {"reason": "رد ساختگی برای آزمون"}).status_code == 403
    suggestion.refresh_from_db()
    assert suggestion.status == "pending" and not Source.objects.exists()


@pytest.mark.parametrize(
    "overrides",
    [
        {"interval_minutes": 1},
        {"category": ""},
        {"entry_url": "https://synthetic-other-shop.ir/item"},
    ],
)
def test_invalid_approval_preserves_pending_suggestion(
    client, reviewer, suggestion, category, overrides
):
    client.force_login(reviewer)
    response = client.post(
        reverse("approve_site", args=[suggestion.pk]), approval_data(category, **overrides)
    )
    assert response.status_code == 400
    assert soup(response).select_one('[role="alert"]')
    suggestion.refresh_from_db()
    assert suggestion.status == "pending" and suggestion.source_id is None
    assert not Source.objects.exists() and not Store.objects.exists()


def test_approval_creates_due_source_once_and_existing_scheduler_can_claim_it(
    client, reviewer, suggestion, category, monkeypatch
):
    client.force_login(reviewer)
    url = reverse("approve_site", args=[suggestion.pk])
    for _ in range(2):
        response = client.post(url, approval_data(category))
        assert response.status_code == 302
    suggestion.refresh_from_db()
    source = Source.objects.get()
    assert suggestion.status == "approved" and suggestion.source_id == source.pk
    assert suggestion.reviewed_by_id == reviewer.pk and suggestion.reviewed_at is not None
    assert source.enabled and source.store.is_active and not source.store.is_demo
    assert not source.allow_private_hosts
    assert source.next_crawl_at <= timezone.now()
    assert source.adapter == "jsonld" and source.interval_minutes == 360
    assert source.config["defaults"] == {"category": category.slug}
    assert source.config["respect_robots"] is True
    assert not CrawlRun.objects.exists() and not ProductPage.objects.exists()
    rejection = client.post(
        reverse("reject_site", args=[suggestion.pk]), {"reason": "درخواست کهنه پس از تأیید"}
    )
    assert rejection.status_code == 400
    suggestion.refresh_from_db()
    source.refresh_from_db()
    assert suggestion.status == "approved" and source.enabled
    dispatch = Mock()
    monkeypatch.setattr("ingestion.tasks.crawl_source_task.delay", dispatch)
    result = crawl_due_sources()
    assert result["scheduled"] == [source.pk]
    assert dispatch.call_args.args == (source.pk,)
    assert dispatch.call_args.kwargs["lease_token"]
    assert not CrawlRun.objects.exists()


def test_rejection_keeps_audit_and_stale_approval_cannot_create_source(
    client, reviewer, suggestion, category
):
    client.force_login(reviewer)
    reason = "این پیشنهاد ساختگی برای آزمون رد می‌شود."
    url = reverse("reject_site", args=[suggestion.pk])
    response = client.post(url, {"reason": reason})
    assert response.status_code == 302
    suggestion.refresh_from_db()
    assert suggestion.status == "rejected" and suggestion.review_note == reason
    assert suggestion.reviewed_by_id == reviewer.pk and suggestion.reviewed_at is not None
    response = client.post(reverse("approve_site", args=[suggestion.pk]), approval_data(category))
    assert response.status_code == 400
    response = client.post(reverse("site_suggest"), public_data(category))
    assert response.status_code == 400
    suggestion.refresh_from_db()
    assert suggestion.status == "rejected" and suggestion.review_note == reason
    assert SiteSuggestion.objects.count() == 1 and not Source.objects.exists()


def test_review_detail_escapes_untrusted_suggestion_text(client, reviewer, suggestion):
    suggestion.name = '<img src=x onerror="alert(1)">'
    suggestion.notes = "<script>window.injected=true</script>"
    suggestion.save(update_fields=["name", "notes"])
    client.force_login(reviewer)
    response = client.get(reverse("site_suggestion_detail", args=[suggestion.pk]))
    assert response.status_code == 200
    page = soup(response)
    assert suggestion.name in page.get_text() and suggestion.notes in page.get_text()
    assert not page.select("img[onerror]")
    assert not any("window.injected" in node.get_text() for node in page.select("script"))
    assert page.select_one("#suggestion-approval-form")
    assert page.select_one("#suggestion-rejection-form")
