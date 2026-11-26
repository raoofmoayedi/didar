import socket
from datetime import timedelta
from email.message import Message
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from catalog.models import Category, CrawlRun, Source, Store
from ingestion.crawlers import JSONLDCrawler
from ingestion.discovery import discover_product_urls
from ingestion.http import CrawlError, SafeHTTPClient
from ingestion.management.commands.configure_live import category_discovery
from ingestion.management.commands.expand_live_catalog import expanded_category_discovery


@pytest.mark.django_db
def test_live_configuration_selects_products_deduplicates_ids_and_keeps_scope_honest():
    Category.objects.create(slug="phone", name="phone")
    html = """<a href="https://evil.example/product/70/mobile/x">foreign</a>
      <a href="/product/30/mobile/old">old</a>
      <div class="item-product"><a href="/product/10/mobile/current">current</a></div>
      <a href="/product/10/mobile/alternate-title">duplicate</a>
      <a href="/product/20/speaker/ad">wrong category</a>
      <a href="/product/40/mobile/blocked">blocked</a>"""

    def get(client, url, **kwargs):
        if url.endswith("robots.txt"):
            return "User-agent: *\nDisallow: /product/40/"
        kwargs["url_guard"](url)
        client.last_url = url
        return html

    with patch.object(SafeHTTPClient, "get", get):
        call_command(
            "configure_live",
            store="farnaa",
            category="phone",
            per_category=3,
            auto_catalog=True,
            stdout=StringIO(),
        )
        call_command(
            "configure_live",
            store="farnaa",
            category="phone",
            per_category=3,
            auto_catalog=True,
            stdout=StringIO(),
        )
    source = Source.objects.get()
    assert Store.objects.count() == 1 and not source.store.is_demo
    assert source.config["allow_structured_identity"] is True
    assert source.config["selection"]["catalog_exhaustive"] is False
    assert source.config["urls"][1:] == [
        "https://farnaa.com/product/10/mobile/current",
        "https://farnaa.com/product/30/mobile/old",
    ]
    assert "registration" not in source.config["defaults"]
    assert "discovery" not in source.config


@pytest.mark.django_db
def test_expand_live_catalog_keeps_existing_seeds_and_adds_verified_sitemap_category():
    Category.objects.create(slug="network", name="network")
    store = Store.objects.create(slug="farnaa", name="Farnaa", website="https://farnaa.com")
    seed = {"url": "https://farnaa.com/product/1/handsfree/one", "brand": "example"}
    source = Source.objects.create(
        key="live-farnaa-audio", adapter="farnaa", base_url=store.website, store=store,
        config={"urls": [seed], "defaults": {"category": "audio"}, "cache_images": True},
    )
    now = timezone.now()
    CrawlRun.objects.create(
        source=source, status="success", started_at=now - timedelta(seconds=1800),
        finished_at=now, coverage={"max_products": 5000},
    )
    CrawlRun.objects.create(
        source=source, status="success", started_at=now,
        finished_at=now + timedelta(seconds=10), coverage={"scope": "configured_urls"},
    )
    call_command("expand_live_catalog", store="farnaa", stdout=StringIO())
    source.refresh_from_db()
    assert source.config["urls"] == [seed]
    assert source.config["crawl_time_limit_seconds"] == 3000
    discovery = source.config["discovery"]
    assert discovery["max_products"] == 5000
    assert discovery["sitemaps"] == [
        {"url": "https://farnaa.com/product-sitemap.xml", "category": "audio"}
    ]
    assert "/product/[0-9]*/headphones-and-headsets/*" in discovery["product_url_patterns"]
    network = Source.objects.get(key="live-farnaa-network")
    assert network.config["defaults"]["category"] == "network"
    assert network.config["discovery"]["product_url_patterns"] == ["/product/[0-9]*/modem/*"]


def test_expanded_technolife_discovers_published_listing_pages_without_query_pagination():
    discovery = expanded_category_discovery("technolife", "phone")
    assert discovery["queryless"] is True
    assert discovery["next_selector"] == ""
    assert "/category/mobile/mobile-phone/*" in discovery["catalog_url_patterns"]
    assert len(discovery["catalog_sitemaps"]) == 3
    assert discovery["max_pages"] == 1000


@pytest.mark.django_db
def test_expand_live_catalog_does_not_replace_configuration_during_manual_crawl():
    store = Store.objects.create(
        slug="technolife", name="Technolife", website="https://www.technolife.com",
    )
    source = Source.objects.create(
        key="live-technolife-phone", adapter="technolife", base_url=store.website, store=store,
        config={"urls": [], "defaults": {"category": "phone"}},
    )
    CrawlRun.objects.create(source=source, status="running")
    with pytest.raises(CommandError, match="active crawl"):
        call_command("expand_live_catalog", store="technolife", stdout=StringIO())
    source.refresh_from_db()
    assert "discovery" not in source.config


@pytest.mark.django_db
def test_recurring_category_configuration_is_opt_in_and_retains_seed_overrides():
    Category.objects.create(slug="phone", name="phone")
    store = Store.objects.create(slug="farnaa", name="Farnaa", website="https://farnaa.com")
    original = {
        "url": "https://farnaa.com/product/1/mobile/old",
        "attributes": {"ram_gb": 12},
    }
    source = Source.objects.create(
        key="live-farnaa-phone", adapter="farnaa", base_url=store.website, store=store,
        config={
            "urls": [original],
            "defaults": {"category": "phone", "attributes": {"package": "standard"}},
            "allow_structured_identity": True,
        },
    )
    html = '<div class="item-product"><span class="title-box">' \
        '<a href="/product/2/mobile/new">New phone</a></span></div>' \
        '<a href="/product/3/speaker/promo">Unrelated promotion</a>'

    def get(client, url, **kwargs):
        if url.endswith("/robots.txt"):
            return "User-agent: *\nAllow: /"
        kwargs["url_guard"](url)
        client.last_url = url
        return html

    with patch.object(SafeHTTPClient, "get", get):
        call_command(
            "configure_live", store="farnaa", category="phone", per_category=2,
            refresh_catalog=True, catalog_pages=2, catalog_products=10, stdout=StringIO(),
        )
    source.refresh_from_db()
    assert source.config["urls"][0] == original
    assert "https://farnaa.com/product/2/mobile/new" in source.config["urls"]
    assert not any("speaker" in str(entry) for entry in source.config["urls"])
    assert source.config["allow_structured_identity"] is True
    assert source.config["defaults"]["attributes"] == {"package": "standard"}
    assert source.config["discovery"] == category_discovery(
        "farnaa", "phone", max_pages=2, max_products=10
    )


@pytest.mark.django_db
def test_configure_live_never_overwrites_an_active_crawl_configuration():
    Category.objects.create(slug="phone", name="phone")
    store = Store.objects.create(slug="farnaa", name="Farnaa", website="https://farnaa.com")
    source = Source.objects.create(
        key="live-farnaa-phone", adapter="farnaa", base_url=store.website, store=store,
        config={"urls": ["https://farnaa.com/product/1/mobile/old"]},
        crawl_lease_expires_at=timezone.now() + timedelta(minutes=5),
    )
    original = source.config
    with (
        patch.object(SafeHTTPClient, "get", return_value="User-agent: *\nAllow: /"),
        pytest.raises(CommandError, match="active crawl"),
    ):
        call_command("configure_live", store="farnaa", category="phone", stdout=StringIO())
    source.refresh_from_db()
    assert source.config == original


@pytest.mark.parametrize("adapter", ["technolife", "farnaa"])
def test_recurring_catalog_selects_only_category_cards_and_observed_pages(adapter):
    definition = category_discovery(adapter, "phone", max_pages=3, max_products=10)
    url = definition["catalogs"][0]["url"]
    base = "https://www.technolife.com" if adapter == "technolife" else "https://farnaa.com"
    if adapter == "technolife":
        html = '<article><section><a href="/product-10/phone"><h2>Phone</h2></a>' \
            '</section></article><footer><a href="/product-20/ad"><h2>Ad</h2></a></footer>'
        expected = base + "/product-10/phone"
    else:
        html = '<div class="item-product"><span class="title-box">' \
            '<a href="/product/10/mobile/phone">Phone</a></span></div>' \
            '<div class="item-product"><span class="title-box">' \
            '<a href="/product/20/speaker/promo">Speaker</a></span></div>' \
            '<article class="plp-card"><h2 class="plp-card__title">' \
            '<a href="/product/11/mobile/new-phone">New phone</a></h2></article>'
        expected = base + "/product/10/mobile/phone"
    source = SimpleNamespace(
        base_url=base,
        config={"discovery": definition, "retries": 0, "timeout_seconds": 2},
    )
    calls = []

    def get(client, target, **kwargs):
        calls.append(target)
        if target.endswith("/robots.txt"):
            return "User-agent: *\nAllow: /"
        kwargs["url_guard"](target)
        return html

    with patch.object(SafeHTTPClient, "get", get):
        result = discover_product_urls(source, SafeHTTPClient(source))
    expected_entries = [{"url": expected, "category": "phone"}]
    if adapter == "farnaa":
        expected_entries.append({"url": base + "/product/11/mobile/new-phone", "category": "phone"})
    assert result["entries"] == expected_entries
    assert calls == [base + "/robots.txt", url]
    assert not result["errors"]


def test_technolife_refresh_accepts_real_canonical_slash_redirect_chain():
    base = "https://www.technolife.com"
    definition = category_discovery("technolife", "phone")
    source = SimpleNamespace(
        base_url=base, allow_private_hosts=False,
        config={"discovery": definition, "timeout_seconds": 2, "retries": 0},
    )

    def category_get(client, url, **kwargs):
        if url.endswith("/robots.txt"):
            return "User-agent: *\nAllow: /"
        kwargs["url_guard"](url)
        return '<article><section><a href="/product-99485/phone-title">' \
            '<h2>Phone</h2></a></section></article>'

    with patch.object(SafeHTTPClient, "get", category_get):
        discovery = discover_product_urls(source, SafeHTTPClient(source))
    assert not discovery["errors"]
    guard = discovery["url_guard"]

    def response(status, location=None):
        result = MagicMock()
        result.status = status
        result.headers = Message()
        result.headers["Content-Type"] = "text/html; charset=utf-8"
        result.getheader.side_effect = lambda key, default=None: {
            "Location": location, "Content-Type": "text/html"
        }.get(key, default)
        result.read1.side_effect = [b"<html>Product</html>", b""]
        return result

    with (
        patch(
            "ingestion.http.socket.getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))],
        ),
        patch("ingestion.http._PinnedHTTPSConnection") as connection,
    ):
        connection.return_value.getresponse.side_effect = [
            response(301, "/product-99485"),
            response(301, "/product-99485/a"),
            response(301, "/product-99485/phone-title"),
            response(200),
        ]
        client = SafeHTTPClient(source)
        assert client.get(base + "/product-99485/", url_guard=guard) == "<html>Product</html>"
        assert client.last_url == base + "/product-99485/phone-title"
        assert connection.call_count == 4
    for unrelated in ["/category/audio", "/account", "/product-letters"]:
        with pytest.raises(CrawlError, match="product scope"):
            guard(base + unrelated)
    with pytest.raises(CrawlError, match="same scheme"):
        guard("https://evil.example/product-99485")


@pytest.mark.parametrize(
    "options",
    [
        {"per_category": 0},
        {"category": "unknown"},
        {"store": "farnaa", "category": "camera"},
        {"catalog_pages": 0},
        {"catalog_products": 501},
        {"refresh_catalog": True, "per_category": 30, "catalog_products": 20},
    ],
)
def test_configuration_rejects_invalid_scope_before_database_or_network(options):
    with pytest.raises(CommandError):
        call_command("configure_live", **options, stdout=StringIO())


def test_prefetch_keeps_results_and_redirects_per_request_and_continues_after_one_error():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Lock

    source = SimpleNamespace(
        config={
            "urls": [
                "https://shop.example/one",
                "https://shop.example/two",
                "https://shop.example/three",
            ]
        },
        base_url="https://shop.example",
    )
    crawler = JSONLDCrawler(source)
    crawler.fetch_concurrency = 2
    crawler.parse_html = lambda html, url, *args: iter([{"html": html, "url": url}])
    barrier, lock = Barrier(2), Lock()
    active, maximum = 0, 0

    def get(client, url, **kwargs):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(active, maximum)
        try:
            if not url.endswith("three"):
                barrier.wait(timeout=5)
            if url.endswith("two"):
                raise CrawlError("one bad page")
            client.last_url = url + "/canonical"
            return url.rsplit("/", 1)[-1]
        finally:
            with lock:
                active -= 1

    # No database is touched by worker threads.
    with patch.object(SafeHTTPClient, "get", get), ThreadPoolExecutor(max_workers=1) as pool:
        rows = pool.submit(lambda: list(crawler.records())).result(timeout=10)
    assert rows == [
        {"html": "one", "url": "https://shop.example/one/canonical"},
        {"html": "three", "url": "https://shop.example/three/canonical"},
    ]
    assert maximum == 2 and len(crawler.errors) == 1
    assert not crawler.coverage["complete_within_configured_scope"]
