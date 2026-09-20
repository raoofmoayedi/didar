"""Automatic discovery cannot admit or crawl a merchant before human approval."""

import json
from io import StringIO
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.utils import timezone

from catalog.models import Category, SiteSuggestion, Source, Store
from ingestion.crawlers import JSONLDCrawler
from ingestion.http import CrawlError, HTTPStatusError, SafeHTTPClient
from ingestion.merchants import discover_merchants, probe_source, register_merchant
from ingestion.site_suggestions import approve_site_suggestion, submit_site_suggestion
from ingestion.tasks import crawl_due_sources

pytestmark = pytest.mark.django_db


@pytest.fixture
def discovery_candidates():
    with (
        patch(
            "ingestion.merchants.directory_candidates",
            return_value=(
                [
                    "https://new-store.ir/product/phone",
                    "http://www.new-store.ir/category/phones",
                ],
                [],
            ),
        ),
        patch("ingestion.merchants.search_candidates", return_value=([], [])),
        patch("ingestion.merchants.inspect_merchant") as inspect,
        patch.object(SafeHTTPClient, "get", side_effect=AssertionError("Unapproved network")),
    ):
        yield inspect
        inspect.assert_not_called()


def test_discovery_waits_for_approval_before_scheduler_can_dispatch(discovery_candidates):
    assert discover_merchants()["status"] == "success"
    suggestion = SiteSuggestion.objects.get()
    assert suggestion.status == "pending"
    assert suggestion.submitted_via == "discovery"
    assert suggestion.source_id is None
    with patch("ingestion.tasks.crawl_source_task.delay") as dispatch:
        assert crawl_due_sources()["scheduled"] == []
        dispatch.assert_not_called()

        reviewer = get_user_model().objects.create_user(
            username="site-reviewer", is_staff=True, is_superuser=True
        )
        approved = approve_site_suggestion(
            suggestion.pk,
            actor=reviewer,
            entry_url=suggestion.url,
            entry_kind="product",
            category=Category.objects.get(slug="phone"),
        )
        assert crawl_due_sources()["scheduled"] == [approved.source_id]
        dispatch.assert_called_once()
        assert dispatch.call_args.args == (approved.source_id,)
    assert SiteSuggestion.objects.count() == 1


def test_automatic_loop_does_not_crawl_its_new_pending_candidates(discovery_candidates):
    with patch("ingestion.tasks.crawl_source_task.delay") as dispatch:
        call_command("auto_crawl", once=True, stdout=StringIO())
    dispatch.assert_not_called()
    assert SiteSuggestion.objects.count() == 1
    assert not Source.objects.exists()
    assert not Store.objects.exists()


@pytest.mark.parametrize("enabled", [True, False])
def test_discovery_preserves_existing_source_and_its_configuration(enabled, discovery_candidates):
    store = Store.objects.create(name="Existing", slug="existing", website="https://new-store.ir")
    source = Source.objects.create(
        store=store,
        key="existing",
        base_url=store.website,
        enabled=enabled,
        config={"custom": "preserve", "defaults": {"category": "phone"}},
    )
    result = discover_merchants()
    assert result["status"] == "success"
    assert result["sources"] == [{"key": "new-store.ir", "status": "already_known"}]
    source.refresh_from_db()
    assert source.enabled == enabled
    assert source.config == {"custom": "preserve", "defaults": {"category": "phone"}}
    assert not SiteSuggestion.objects.exists()


@pytest.mark.parametrize("status", ["pending", "rejected"])
def test_rediscovery_never_reopens_or_overwrites_prior_suggestion(status, discovery_candidates):
    suggestion = submit_site_suggestion(name="User's original name", url="https://new-store.ir/")
    if status == "rejected":
        suggestion.status = status
        suggestion.reviewed_at = timezone.now()
        suggestion.review_note = "Not an eligible shop"
        suggestion.save()
    assert discover_merchants()["status"] == "success"
    suggestion.refresh_from_db()
    assert suggestion.status == status
    assert suggestion.name == "User's original name"
    assert suggestion.submitted_via == "public"
    assert SiteSuggestion.objects.count() == 1
    assert not Source.objects.exists()


def test_legacy_registration_helper_cannot_create_unapproved_source():
    probe = probe_source("https://new-store.ir")
    with pytest.raises(CrawlError, match="administrator approval"):
        register_merchant(probe, "Unapproved", ["https://new-store.ir/product/a"], [])
    assert not Source.objects.exists()
    assert not Store.objects.exists()


def explicit_crawler():
    return JSONLDCrawler(
        Source(
            base_url="https://robot-store.ir",
            config={
                "urls": ["https://robot-store.ir/product/a"],
                "defaults": {"category": "monitor"},
                "respect_robots": True,
            },
        )
    )


def product_html():
    product = {
        "@type": "Product",
        "name": "Monitor",
        "sku": "a",
        "offers": {"@type": "Offer", "price": 10000, "priceCurrency": "IRT"},
    }
    return '<script type="application/ld+json">' + json.dumps(product) + "</script>"


def test_explicit_jsonld_respects_robots_before_fetching_product():
    fetched = []

    def get(client, url, *, url_guard=None, **kwargs):
        if url_guard:
            url_guard(url)
        fetched.append(url)
        if url.endswith("/robots.txt"):
            return "User-agent: *\nDisallow: /product/"
        pytest.fail("A forbidden product was fetched")

    crawler = explicit_crawler()
    with patch.object(SafeHTTPClient, "get", get):
        assert list(crawler.records()) == []
    assert fetched == ["https://robot-store.ir/robots.txt"]
    assert "robots.txt disallows" in crawler.errors[0]["error"]


@pytest.mark.parametrize("status", [404, 403])
def test_explicit_jsonld_robots_failure_policy(status):
    fetched = []

    def get(client, url, *, url_guard=None, **kwargs):
        if url_guard:
            url_guard(url)
        fetched.append(url)
        if url.endswith("/robots.txt"):
            raise HTTPStatusError(status, url)
        return product_html()

    with patch.object(SafeHTTPClient, "get", get):
        if status == 404:
            assert len(list(explicit_crawler().records())) == 1
            assert fetched[-1] == "https://robot-store.ir/product/a"
        else:
            with pytest.raises(CrawlError, match="HTTP 403"):
                list(explicit_crawler().records())
            assert fetched == ["https://robot-store.ir/robots.txt"]


def test_explicit_jsonld_redirect_guard_rejects_robots_forbidden_destination():
    def get(client, url, *, url_guard=None, **kwargs):
        if url.endswith("/robots.txt"):
            return "User-agent: *\nDisallow: /private"
        url_guard("https://robot-store.ir/private/redirected")
        pytest.fail("The forbidden redirect was followed")

    crawler = explicit_crawler()
    with patch.object(SafeHTTPClient, "get", get):
        assert list(crawler.records()) == []
    assert "robots.txt disallows" in crawler.errors[0]["error"]
