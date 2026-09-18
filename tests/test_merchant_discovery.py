import json
import socket
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from catalog.models import Category, MerchantDiscoveryRun, Source, Store
from ingestion.http import CrawlError, CrossOriginRedirect, HTTPStatusError, SafeHTTPClient
from ingestion.merchants import (
    directory_candidates,
    discover_merchants,
    inspect_merchant,
    probe_source,
    register_merchant,
)
from ingestion.phone_crawler import PhoneJSONLDCrawler

pytestmark = pytest.mark.django_db


def product_html(title="گوشی موبایل مدل Alpha 5G", **extra):
    product = {
        "@type": "Product",
        "name": title,
        "sku": "alpha",
        "model": "Alpha 5G",
        "brand": {"name": "Example"},
        "additionalProperty": [
            {"name": "storage_gb", "value": 128},
            {"name": "ram_gb", "value": 8},
            {"name": "package", "value": "standard"},
        ],
        "offers": {
            "@type": "Offer",
            "price": "20000000",
            "priceCurrency": "IRT",
            "availability": "https://schema.org/InStock",
            "itemCondition": "https://schema.org/NewCondition",
        },
        **extra,
    }
    return '<script type="application/ld+json">' + json.dumps(product) + "</script>"


def fake_get(client, url, **kwargs):
    if url.endswith("/robots.txt"):
        return "User-agent: *\nDisallow: /private"
    if kwargs.get("url_guard"):
        kwargs["url_guard"](url)
    client.last_url = url
    if "/product/" in url:
        return product_html()
    return '<meta property="og:site_name" content="فروشگاه جدید"><a href="/product/alpha">گوشی موبایل آلفا</a><a href="http://127.0.0.1/product/a">گوشی</a>'


def test_discovers_registers_and_crawls_unlisted_merchant_without_user_urls():
    from catalog.models import BaseProduct, SourceVariant
    from ingestion.services import crawl_source
    from matching.services import match_variant

    with (
        patch("ingestion.merchants.search_candidates", return_value=([], [])),
        patch(
            "ingestion.merchants.directory_candidates", return_value=(["https://new.example/"], [])
        ),
        patch.object(SafeHTTPClient, "get", fake_get),
    ):
        result = discover_merchants()
        assert result["status"] == "success"
        source = Source.objects.get()
        assert source.adapter == "phone-jsonld"
        assert source.store.name == "فروشگاه جدید"
        assert source.config["urls"] == ["https://new.example/product/alpha"]
        assert source.config["discovery"]["catalogs"] == ["https://new.example/"]
        crawl = crawl_source(source)
        assert crawl["processed"] == 1, crawl
        variant = SourceVariant.objects.get()
        match_variant(variant, use_llm=False)
        assert BaseProduct.objects.count() == 1
        assert variant.offers.get().registration == "unknown"
        assert discover_merchants()["status"] == "not_due"


def test_one_unreachable_merchant_does_not_stop_other_candidates():
    with (
        patch("ingestion.merchants.search_candidates", return_value=([], [])),
        patch(
            "ingestion.merchants.directory_candidates",
            return_value=(["https://bad.example/", "https://new.example/"], []),
        ),
        patch.object(SafeHTTPClient, "get", fake_get),
    ):
        original = inspect_merchant

        def inspect(urls):
            if "bad." in urls[0]:
                raise CrawlError("offline")
            return original(urls)

        with patch("ingestion.merchants.inspect_merchant", side_effect=inspect):
            result = discover_merchants()
    assert result["status"] == "partial"
    assert len(result["sources"]) == 1
    assert Store.objects.count() == 1


def test_search_failure_is_recorded_without_fake_store_or_silent_success():
    with (
        patch("ingestion.merchants.search_candidates", return_value=([], [{"error": "blocked"}])),
        patch("ingestion.merchants.directory_candidates", side_effect=CrawlError("offline")),
    ):
        result = discover_merchants()
    assert result["status"] == "failed"
    assert not Store.objects.exists()
    assert MerchantDiscoveryRun.objects.get().finished_at


def test_discovery_lease_does_not_start_duplicate_work():
    MerchantDiscoveryRun.objects.create()
    with patch("ingestion.merchants.search_candidates") as search:
        assert discover_merchants(force=True)["status"] == "running"
    search.assert_not_called()


def test_register_is_idempotent_and_preserves_disabled_source_and_registration():
    probe = probe_source("https://new.example")
    probe.adapter = "phone-jsonld"
    first, _ = register_merchant(probe, "shop", ["https://new.example/product/a"], [])
    first.config["defaults"]["registration"] = "registered"
    first.save()
    second, _ = register_merchant(probe, "shop", ["https://new.example/product/b"], [])
    assert first.pk == second.pk
    assert second.config["defaults"]["registration"] == "registered"
    assert len(second.config["urls"]) == 2
    second.enabled = False
    second.save()
    _, status = register_merchant(probe, "shop", ["https://new.example/product/c"], [])
    assert status == "disabled"
    second.refresh_from_db()
    assert len(second.config["urls"]) == 2


def test_active_crawl_configuration_is_not_overwritten():
    probe = probe_source("https://new.example")
    probe.adapter = "phone-jsonld"
    source, _ = register_merchant(probe, "shop", ["https://new.example/product/a"], [])
    source.crawl_lease_expires_at = timezone.now() + timedelta(minutes=10)
    source.save()
    _, status = register_merchant(probe, "shop", ["https://new.example/product/b"], [])
    assert status == "leased"
    source.refresh_from_db()
    assert source.config["urls"] == ["https://new.example/product/a"]


def test_registration_preserves_existing_per_url_identity_overrides():
    probe = probe_source("https://new.example")
    probe.adapter = "phone-jsonld"
    source, _ = register_merchant(probe, "shop", ["https://new.example/product/a"], [])
    entry = {"url": "https://new.example/product/a", "attributes": {"ram_gb": 12}}
    source.config["urls"] = [entry]
    source.save()
    refreshed, _ = register_merchant(
        probe, "shop", [entry["url"], "https://new.example/product/b"], []
    )
    assert refreshed.config["urls"][0] == entry


def test_directory_sufficient_candidates_do_not_depend_on_search_engines():
    with (
        patch(
            "ingestion.merchants.directory_candidates", return_value=(["https://new.example/"], [])
        ),
        patch("ingestion.merchants.search_candidates") as search,
        patch.object(SafeHTTPClient, "get", fake_get),
    ):
        assert discover_merchants(max_stores=1)["status"] == "success"
    search.assert_not_called()


@pytest.mark.parametrize(
    "url", ["file:///a", "http://user:password@shop.example/a", "https://shop.example:1234/a"]
)
def test_bad_candidate_urls_are_rejected(url):
    with pytest.raises(CrawlError):
        probe_source(url)


def test_private_dns_candidate_is_never_contacted():
    from ingestion.http import validate_source_url

    source = probe_source("http://127.0.0.1/")
    with pytest.raises(CrawlError, match="Private"):
        validate_source_url(source, source.base_url)


def test_phone_adapter_rejects_accessories_and_does_not_invent_package():
    crawler = PhoneJSONLDCrawler(probe_source("https://shop.example"))
    with pytest.raises(CrawlError, match="No supported phone"):
        list(
            crawler.parse_html(
                product_html("قاب گوشی موبایل Alpha"), "https://shop.example/product/a"
            )
        )
    records = list(
        crawler.parse_html(product_html(additionalProperty=[]), "https://shop.example/product/a")
    )
    assert "package" not in records[0]["variants"][0]["attributes"]
    assert "source_identity" not in records[0]["variants"][0]["attributes"]


def test_directory_extracts_websites_from_changing_profiles_not_fixed_merchants():
    pages = {
        "https://emalls.ir/robots.txt": "User-agent: *\nDisallow: /private",
        "https://emalls.ir/": '<a href="/phones">لیست قیمت گوشی موبایل</a>',
        "https://emalls.ir/phones": '<a href="/phone~id~1">phone</a>',
        "https://emalls.ir/phone~id~1": '<a class="shoplogotitle" href="/Shop/987/">shop</a>',
        "https://emalls.ir/Shop/987/": '<a href="https://unknown.example/">https://unknown.example/</a><a href="https://ads.example/">ad</a>',
    }

    def get(client, url, **kwargs):
        if kwargs.get("url_guard"):
            kwargs["url_guard"](url)
        return pages[url]

    with patch.object(SafeHTTPClient, "get", get):
        candidates, errors = directory_candidates()
    assert candidates == ["https://unknown.example/"]
    assert errors == []


def test_robots_block_prevents_registration():
    Category.objects.create(slug="phone", name="phone")

    def get(client, url, **kwargs):
        if url.endswith("/robots.txt"):
            return "User-agent: *\nDisallow: /"
        pytest.fail("disallowed page fetched")

    with patch.object(SafeHTTPClient, "get", get), pytest.raises(CrawlError):
        inspect_merchant(["https://shop.example/"])


def test_404_robots_allows_probe_but_403_does_not():
    from ingestion.merchants import robots_client

    for status in (404, 403):
        with patch.object(SafeHTTPClient, "get", side_effect=HTTPStatusError(status, "robots")):
            if status == 404:
                _, guard = robots_client(probe_source("https://shop.example"))
                guard("https://shop.example/a")
            else:
                with pytest.raises(CrawlError):
                    robots_client(probe_source("https://shop.example"))


def test_auto_command_rejects_invalid_limit_before_network():
    with pytest.raises(CommandError):
        call_command("auto_crawl", once=True, max_stores=0)


def test_observed_upgrade_and_www_redirects_use_fresh_robots_and_canonical_urls():
    Category.objects.create(slug="phone", name="phone")
    calls = []

    def get(client, url, **kwargs):
        calls.append(url)
        if url == "http://shop.example/robots.txt":
            raise CrossOriginRedirect(url, "https://shop.example/robots.txt")
        if url == "https://shop.example/robots.txt":
            raise CrossOriginRedirect(url, "https://www.shop.example/robots.txt")
        return fake_get(client, url, **kwargs)

    with patch.object(SafeHTTPClient, "get", get):
        source, _, products, _, errors = inspect_merchant(["http://shop.example/"])
    assert source.base_url == "https://www.shop.example"
    assert products == ["https://www.shop.example/product/alpha"]
    assert errors == []
    assert calls[:3] == [
        "http://shop.example/robots.txt",
        "https://shop.example/robots.txt",
        "https://www.shop.example/robots.txt",
    ]
    assert not any(url == "http://shop.example/" for url in calls)


def test_canonical_product_redirect_preserves_changed_path_after_robots_check():
    Category.objects.create(slug="phone", name="phone")
    calls = []

    def get(client, url, **kwargs):
        calls.append(url)
        if url == "http://shop.example/product/old":
            raise CrossOriginRedirect(url, "https://www.shop.example/product/new")
        return fake_get(client, url, **kwargs)

    with patch.object(SafeHTTPClient, "get", get):
        source, _, products, _, _ = inspect_merchant(
            ["http://shop.example/product/old"], max_pages=1
        )
    assert source.base_url == "https://www.shop.example"
    assert products == ["https://www.shop.example/product/new"]
    assert calls[-2:] == [
        "https://www.shop.example/robots.txt",
        "https://www.shop.example/product/new",
    ]


@pytest.mark.parametrize(
    "target",
    [
        "http://www.shop.example/robots.txt",
        "https://other.example/robots.txt",
        "https://shop.example.evil.test/robots.txt",
        "https://sub.shop.example/robots.txt",
        "https://shop.example:80/robots.txt",
        "https://www.shop.example:444/robots.txt",
        "https://user:password@www.shop.example/robots.txt",
        "http://127.0.0.1/robots.txt",
    ],
)
def test_canonical_discovery_rejects_downgrade_unrelated_host_port_and_credentials(target):
    with patch.object(
        SafeHTTPClient,
        "get",
        side_effect=CrossOriginRedirect("https://shop.example/robots.txt", target),
    ) as get:
        with pytest.raises(CrawlError):
            inspect_merchant(["https://shop.example/"])
    get.assert_called_once()


def test_canonical_origin_robots_denial_cannot_be_bypassed():
    calls = []

    def get(client, url, **kwargs):
        calls.append(url)
        if url == "http://shop.example/robots.txt":
            raise CrossOriginRedirect(url, "https://shop.example/robots.txt")
        if url == "https://shop.example/robots.txt":
            return "User-agent: *\nDisallow: /"
        pytest.fail("A disallowed product page was fetched")

    with patch.object(SafeHTTPClient, "get", get), pytest.raises(CrawlError):
        inspect_merchant(["http://shop.example/product/alpha"])
    assert calls == ["http://shop.example/robots.txt", "https://shop.example/robots.txt"]


def test_canonical_redirect_loop_is_bounded():
    def get(client, url, **kwargs):
        target = (
            "https://www.shop.example/robots.txt"
            if url == "https://shop.example/robots.txt"
            else "https://shop.example/robots.txt"
        )
        raise CrossOriginRedirect(url, target)

    with patch.object(SafeHTTPClient, "get", get) as get:
        with pytest.raises(CrawlError, match="redirect loop"):
            inspect_merchant(["https://shop.example/"])


def test_probe_deadline_allows_next_merchant_and_does_not_ignore_failed_robots():
    clock = [100.0]
    calls = []

    def get(client, url, **kwargs):
        calls.append(url)
        if "slow.example" in url:
            clock[0] += 61
            raise CrawlError("HTTP request timed out")
        return fake_get(client, url, **kwargs)

    with (
        patch("ingestion.merchants.time.monotonic", side_effect=lambda: clock[0]),
        patch.object(SafeHTTPClient, "get", get),
        patch("ingestion.merchants.search_candidates", return_value=([], [])),
        patch(
            "ingestion.merchants.directory_candidates",
            return_value=(["https://slow.example/", "https://new.example/"], []),
        ),
    ):
        result = discover_merchants(max_stores=2)
    assert result["status"] == "partial"
    assert len(result["sources"]) == 1
    assert [url for url in calls if "slow.example" in url] == [
        "https://slow.example/robots.txt"
    ]


def test_probe_deadline_is_shared_across_canonical_origins():
    clock = [100.0]
    calls = []

    def get(client, url, **kwargs):
        calls.append(url)
        if url == "http://shop.example/robots.txt":
            clock[0] += 59
            raise CrossOriginRedirect(url, "https://shop.example/robots.txt")
        assert client.timeout <= 1
        clock[0] += 2
        return "User-agent: *\nDisallow:"

    with (
        patch("ingestion.merchants.time.monotonic", side_effect=lambda: clock[0]),
        patch.object(SafeHTTPClient, "get", get),
        pytest.raises(CrawlError, match="time budget"),
    ):
        inspect_merchant(["http://shop.example/product/alpha"])
    assert calls == ["http://shop.example/robots.txt", "https://shop.example/robots.txt"]


def test_canonical_redirect_revalidates_dns_before_connecting_to_new_origin():
    resolved = []

    def dns(host, port, **kwargs):
        resolved.append(host)
        address = "127.0.0.1" if host.startswith("www.") else "8.8.8.8"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    with (
        patch("ingestion.http.socket.getaddrinfo", side_effect=dns),
        patch("ingestion.http._PinnedHTTPSConnection") as connection,
    ):
        connection.return_value.getresponse.return_value = SimpleNamespace(
            status=301,
            getheader=lambda key: "https://www.shop.example/robots.txt",
        )
        with pytest.raises(CrawlError, match="addresses are forbidden"):
            inspect_merchant(["https://shop.example/"])
    assert resolved == ["shop.example", "www.shop.example"]
    connection.assert_called_once()
    assert connection.call_args.args[:3] == ("shop.example", 443, "8.8.8.8")


def test_configured_http_client_still_blocks_canonical_redirect_without_following_it():
    with (
        patch(
            "ingestion.http.socket.getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))],
        ) as dns,
        patch("ingestion.http._PinnedHTTPSConnection") as connection,
    ):
        connection.return_value.getresponse.return_value = SimpleNamespace(
            status=301,
            getheader=lambda key: "https://www.shop.example/product/alpha",
        )
        with pytest.raises(CrossOriginRedirect) as error:
            SafeHTTPClient(probe_source("https://shop.example")).get(
                "https://shop.example/product/alpha"
            )
    assert error.value.from_url == "https://shop.example/product/alpha"
    assert error.value.target_url == "https://www.shop.example/product/alpha"
    dns.assert_called_once()
    connection.assert_called_once()
