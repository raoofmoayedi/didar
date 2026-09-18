"""A bounded refresh must not confuse normal coverage limits with failures."""

import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from catalog.models import Category, CrawlRun, Source, Store
from ingestion.http import CrawlError, SafeHTTPClient
from ingestion.tasks import crawl_source_task

pytestmark = pytest.mark.django_db
BASE = "https://shop.example"


def product_html(identifier, *, currency="IRT"):
    product = {
        "@type": "Product",
        "sku": identifier,
        "name": "Samsung Galaxy A56 256GB",
        "brand": "Samsung",
        "model": "Galaxy A56",
        "additionalProperty": [
            {"name": "storage_gb", "value": 256},
            {"name": "ram_gb", "value": 8},
            {"name": "package", "value": "standard"},
        ],
        "offers": {
            "@type": "Offer",
            "price": "20000000",
            "priceCurrency": currency,
            "availability": "https://schema.org/InStock",
        },
    }
    return '<script type="application/ld+json">' + json.dumps(product) + "</script>"


def refresh_source(**discovery):
    Category.objects.get_or_create(slug="phone", defaults={"name": "Phone"})
    store = Store.objects.create(slug="bounded-shop", name="Shop", website=BASE)
    return Source.objects.create(
        key="bounded-phone",
        store=store,
        adapter="jsonld",
        base_url=BASE,
        interval_minutes=360,
        config={
            "defaults": {"category": "phone"},
            "discovery": {
                "catalogs": [BASE + "/catalog"],
                "catalog_url_patterns": ["/catalog"],
                "product_selector": "a.product",
                "product_url_patterns": ["/p/*"],
                "next_selector": "a.next",
                "bounded_refresh": True,
                "skip_disallowed_pagination": True,
                "max_pages": 5,
                "max_products": 10,
                **discovery,
            },
        },
    )


def http_pages(routes, calls):
    def get(client, url, **kwargs):
        if kwargs.get("url_guard"):
            kwargs["url_guard"](url)
        calls.append(url)
        client.last_url = url
        result = routes[url]
        if isinstance(result, Exception):
            raise result
        return result

    return get


@pytest.mark.parametrize("boundary", ["max_products", "max_pages", "robots_pagination", "combined"])
def test_bounded_discovery_completes_task_on_normal_schedule_without_claiming_full_coverage(
    boundary, django_capture_on_commit_callbacks
):
    source = refresh_source(
        max_products=1 if boundary == "max_products" else 2 if boundary == "combined" else 10,
        max_pages=1 if boundary == "max_pages" else 5,
    )
    if boundary == "combined":
        source.config["urls"] = [BASE + "/p/seed"]
        source.save(update_fields=["config"])
    policy = "User-agent: *\nAllow: /"
    if boundary == "robots_pagination":
        policy += "\nDisallow: /catalog?page="
    catalog = '<a class="product" href="/p/1">One</a>'
    if boundary in {"max_products", "combined"}:
        catalog += '<a class="product" href="/p/2">Two</a>'
    else:
        catalog += '<a class="next" href="?page=2">Next</a>'
    calls = []
    routes = {
        BASE + "/robots.txt": policy,
        BASE + "/catalog": catalog,
        BASE + "/p/1": product_html("one"),
        BASE + "/p/2": product_html("two"),
        BASE + "/p/seed": product_html("seed"),
    }
    before = timezone.now()
    with (
        patch.object(SafeHTTPClient, "get", http_pages(routes, calls)),
        patch("ingestion.tasks._dispatch_pending_matching"),
        patch("ingestion.services._retire_legacy_jsonld_variants") as retirement,
        django_capture_on_commit_callbacks(execute=True),
    ):
        result = crawl_source_task(source.pk)
    retirement.assert_not_called()
    source.refresh_from_db()
    run = CrawlRun.objects.get()
    assert result["status"] == run.status == "success"
    assert result["failed"] == run.failed == 0
    assert result["processed"] > 0
    assert not run.coverage["complete_within_configured_scope"]
    assert not run.coverage["entire_store_catalog_verified"]
    assert run.coverage["scheduled_refresh_complete"]
    expected_limit = "combined_max_products" if boundary == "combined" else boundary
    assert expected_limit in run.coverage["scope_limits"]
    assert source.next_crawl_at == run.finished_at + timedelta(hours=6)
    assert source.next_crawl_at >= before + timedelta(hours=6)
    assert not source.crawl_lease_token and source.crawl_lease_expires_at is None
    assert BASE + "/catalog?page=2" not in calls


@pytest.mark.parametrize("failure", ["network", "selector", "record"])
def test_real_errors_still_fail_bounded_refresh_and_schedule_retry(
    failure, django_capture_on_commit_callbacks
):
    source = refresh_source(max_products=2)
    source.config["urls"] = [BASE + "/p/seed"]
    source.save(update_fields=["config"])
    catalog = '<a class="product" href="/p/1">One</a><a class="product" href="/p/2">Two</a>'
    if failure == "selector":
        catalog = '<p>Listing structure changed</p><a class="next" href="?page=2">Next</a>'
    routes = {
        BASE + "/robots.txt": "User-agent: *\nDisallow: /catalog?page=",
        BASE + "/catalog": catalog,
        BASE + "/p/seed": product_html("seed"),
        BASE + "/p/1": (
            CrawlError("Upstream timeout")
            if failure == "network"
            else product_html("one", currency="unsupported" if failure == "record" else "IRT")
        ),
        BASE + "/p/2": product_html("two"),
    }
    with (
        patch.object(SafeHTTPClient, "get", http_pages(routes, [])),
        patch("ingestion.tasks._dispatch_pending_matching"),
        django_capture_on_commit_callbacks(execute=True),
        pytest.raises(RuntimeError, match="crawl partial"),
    ):
        crawl_source_task(source.pk)
    source.refresh_from_db()
    run = CrawlRun.objects.get()
    assert run.failed > 0 and run.errors
    assert not run.coverage["scheduled_refresh_complete"]
    assert not run.coverage["complete_within_configured_scope"]
    assert run.finished_at < source.next_crawl_at < run.finished_at + timedelta(minutes=2)
    assert not source.crawl_lease_token and source.crawl_lease_expires_at is None


def test_non_opted_in_discovery_keeps_strict_incomplete_scope_failure():
    source = refresh_source(bounded_refresh=False, max_products=1)
    routes = {
        BASE + "/robots.txt": "User-agent: *\nAllow: /",
        BASE + "/catalog": '<a class="product" href="/p/1">One</a>',
        BASE + "/p/1": product_html("one"),
    }
    with (
        patch.object(SafeHTTPClient, "get", http_pages(routes, [])),
        pytest.raises(RuntimeError, match="scope is incomplete"),
    ):
        crawl_source_task(source.pk)
    assert CrawlRun.objects.get().failed == 1
