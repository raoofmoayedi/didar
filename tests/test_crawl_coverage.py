"""Known catalog ground truth through real local HTTP, discovery and persistence."""

import json
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from types import SimpleNamespace

import pytest
from django.contrib.admin.sites import AdminSite
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from catalog.admin import SourceAdmin
from catalog.models import (
    Category,
    CrawlRun,
    Offer,
    PageSnapshot,
    RetailerProductPage,
    RetailerVariant,
    Source,
    Store,
)
from ingestion.http import CrawlError, HTTPStatusError, SafeHTTPClient
from ingestion.services import crawl_source, ingest_record


@pytest.fixture
def shop_server():
    requests = []
    routes = {
        "/robots.txt": (200, "text/plain", "User-agent: *\nDisallow: /blocked\n"),
        "/catalog": (
            200,
            "text/html",
            '<a class="product" href="/product/1#photo">one</a><a rel="next" href="/catalog?page=2">next</a>',
        ),
        "/catalog?page=2": (
            200,
            "text/html",
            '<a class="product" href="/product/1">repeat</a><a class="product" href="/product/2">two</a><a rel="next" href="/catalog">cycle</a>',
        ),
        "/redirect-blocked": (302, "text/plain", "/blocked"),
        "/blocked": (200, "text/html", "must not fetch"),
        "/%DA%AF%D9%88%D8%B4%DB%8C": (200, "text/html", "unicode path"),
    }
    for number in (1, 2):
        product = {
            "@type": "Product",
            "sku": f"sku-{number}",
            "name": f"Phone {number}",
            "brand": "Samsung",
            "model": f"S{number}",
            "additionalProperty": [
                {"name": "storage_gb", "value": 256},
                {"name": "ram_gb", "value": 8},
                {"name": "package", "value": "single"},
            ],
            "offers": {
                "@type": "Offer",
                "price": 1000000 * number,
                "priceCurrency": "IRT",
                "availability": "https://schema.org/InStock",
            },
        }
        routes[f"/product/{number}"] = (
            200,
            "text/html",
            '<script type="application/ld+json">' + json.dumps(product) + "</script>",
        )

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            status, content_type, body = routes.get(self.path, (404, "text/plain", "missing"))
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            if status == 302:
                self.send_header("Location", body)
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.05), daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", routes, requests
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


@pytest.fixture
def discovered_source(db, shop_server):
    origin, _, _ = shop_server
    Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(slug="local-shop", name="Local fixture")
    return Source.objects.create(
        key="local-shop",
        store=store,
        base_url=origin,
        adapter="jsonld",
        allow_private_hosts=True,
        config={
            "retries": 0,
            "defaults": {"category": "phone"},
            "discovery": {
                "catalogs": [origin + "/catalog"],
                "product_selector": "a.product",
                "next_selector": "a[rel=next]",
            },
        },
    )


def test_entire_known_fixture_is_discovered_once_and_idempotent(discovered_source, shop_server):
    _, _, requests = shop_server
    preview = crawl_source(discovered_source, dry_run=True)
    assert preview["status"] == "success"
    assert preview["processed"] == preview["variants"] == 2
    assert not CrawlRun.objects.exists() and not RetailerProductPage.objects.exists()
    requests.clear()
    result = crawl_source(discovered_source)
    assert result["status"] == "success"
    assert result["coverage"]["complete_within_configured_scope"] is True
    assert result["coverage"]["entire_store_catalog_verified"] is False
    assert result["coverage"]["catalog_pages"] == 2
    assert result["coverage"]["fetched_product_pages"] == 2
    assert requests.count("/product/1") == requests.count("/product/2") == 1
    assert set(RetailerProductPage.objects.values_list("external_id", flat=True)) == {"sku-1", "sku-2"}
    assert (
        RetailerVariant.objects.count() == Offer.objects.count() == PageSnapshot.objects.count() == 2
    )
    assert CrawlRun.objects.get().coverage == result["coverage"]
    second = crawl_source(discovered_source)
    assert second["new_variant_ids"] == []
    assert second["variant_ids"] == result["variant_ids"]
    assert PageSnapshot.objects.count() == 2


def test_product_limit_is_persisted_as_partial_and_cli_failure(discovered_source):
    discovered_source.config["discovery"]["max_products"] = 1
    discovered_source.save()
    with pytest.raises(CommandError, match="failure"):
        call_command("crawl", source=discovered_source.key, stdout=StringIO())
    run = CrawlRun.objects.get()
    assert run.status == "partial" and run.failed > 0 and run.processed == 1
    assert run.coverage["truncated"] is True
    assert run.coverage["complete_within_configured_scope"] is False


def test_broken_product_does_not_hide_valid_sibling_or_claim_complete(
    discovered_source, shop_server
):
    _, routes, _ = shop_server
    routes["/product/2"] = (200, "text/html", "<p>broken product data</p>")
    result = crawl_source(discovered_source)
    assert result["status"] == "partial" and result["processed"] == 1
    assert result["coverage"]["complete_within_configured_scope"] is False
    assert result["failed"] > 0 and RetailerProductPage.objects.count() == 1


def test_http_guard_blocks_redirect_and_supports_unicode_and_status(discovered_source, shop_server):
    origin, _, requests = shop_server
    client = SafeHTTPClient(discovered_source)

    def guard(url):
        if url.endswith("/blocked"):
            raise CrawlError("blocked by guard")

    with pytest.raises(CrawlError, match="blocked by guard"):
        client.get(origin + "/redirect-blocked", url_guard=guard)
    assert "/blocked" not in requests
    assert client.get(origin + "/گوشی") == "unicode path"
    with pytest.raises(HTTPStatusError) as exc:
        client.get(origin + "/missing", content_types=("text/plain",))
    assert exc.value.status_code == 404


def test_variant_identity_overrides_parent_without_accidental_merge(discovered_source):
    record = {
        "url": discovered_source.base_url + "/group",
        "title": "Different models",
        "category": "phone",
        "brand": "Samsung",
        "model": "fallback",
        "attributes": {"storage_gb": 256, "ram_gb": 8, "package": "single"},
        "variants": [
            {
                "external_id": "a",
                "brand": "Samsung",
                "model": "S24",
                "price": 1000,
                "currency": "IRT",
            },
            {
                "external_id": "b",
                "brand": "Samsung",
                "model": "S25",
                "price": 2000,
                "currency": "IRT",
            },
        ],
    }
    a, b = ingest_record(discovered_source, record)
    assert (a.model, b.model) == ("s24", "s25")
    assert a.identity_hash != b.identity_hash


def test_configured_url_duplicates_are_fetched_once(discovered_source, shop_server):
    origin, _, requests = shop_server
    discovered_source.config = {
        "urls": [origin + "/product/1", origin + "/product/1#photo"],
        "defaults": {"category": "phone"},
    }
    result = crawl_source(discovered_source)
    assert result["status"] == "success" and result["processed"] == 1
    assert requests.count("/product/1") == 1
    assert result["coverage"]["configured_urls"] == 1


def test_status_command_reports_actual_configuration_and_persisted_scope(discovered_source):
    output = StringIO()
    call_command("crawl_status", stdout=output)
    first = json.loads(output.getvalue())
    assert first["active_live_sources"] == 1
    assert first["sources"][0]["last_run"] is None
    assert first["entire_store_catalog_verified"] is False
    crawl_source(discovered_source)
    output = StringIO()
    call_command("crawl_status", stdout=output)
    last = json.loads(output.getvalue())["sources"][0]["last_run"]
    assert last["status"] == "success" and last["processed"] == 2
    assert last["coverage"]["complete_within_configured_scope"] is True


def test_source_admin_metadata_edit_cannot_restore_stale_worker_lease(discovered_source):
    expiry = timezone.now() + timedelta(minutes=10)
    Source.objects.filter(pk=discovered_source.pk).update(
        crawl_lease_token="new-worker",
        crawl_lease_expires_at=expiry,
    )
    discovered_source.interval_minutes = 100
    admin = SourceAdmin(Source, AdminSite())
    admin.save_model(
        None, discovered_source, SimpleNamespace(changed_data=["interval_minutes"]), True
    )
    discovered_source.refresh_from_db()
    assert discovered_source.interval_minutes == 100
    assert discovered_source.crawl_lease_token == "new-worker"
    assert discovered_source.crawl_lease_expires_at == expiry


def test_redirected_product_uses_final_url_for_relative_metadata(discovered_source, shop_server):
    origin, routes, _ = shop_server
    routes["/old-product"] = (302, "text/plain", "/products/new/index")
    product = {
        "@type": "Product",
        "sku": "redirected",
        "name": "Redirected product",
        "image": "photo.jpg",
        "offers": {"@type": "Offer", "price": 1000, "priceCurrency": "IRT"},
    }
    routes["/products/new/index"] = (
        200,
        "text/html",
        '<script type="application/ld+json">' + json.dumps(product) + "</script>",
    )
    discovered_source.config = {
        "urls": [origin + "/old-product"],
        "defaults": {"category": "phone"},
    }
    result = crawl_source(discovered_source)
    assert result["status"] == "success"
    assert RetailerProductPage.objects.get().url == origin + "/products/new/index"
    assert RetailerVariant.objects.get().image_url == origin + "/products/new/photo.jpg"


def test_seed_metadata_merges_compatible_attributes_without_losing_defaults(discovered_source):
    origin = discovered_source.base_url
    discovered_source.config["defaults"]["attributes"] = {"region": "global"}
    discovered_source.config["urls"] = [
        {"url": origin + "/product/1", "attributes": {"network": "5g"}}
    ]
    discovered_source.config["discovery"]["catalogs"] = [
        {"url": origin + "/catalog", "attributes": {"revision": "2026"}}
    ]
    result = crawl_source(discovered_source)
    assert result["status"] == "success" and result["processed"] == 2
    variant = RetailerVariant.objects.get(page__external_id="sku-1")
    assert variant.attributes["region"] == "global"
    assert variant.attributes["network"] == "5g"
    assert "revision" not in variant.attributes
    assert str(variant.attributes["unverified_identity_attributes"]["revision"]) == "2026"
    snapshot = variant.offers.get().observations.get().snapshot.raw_data
    item = snapshot["variants"][0]
    assert "revision" not in item["_identity_evidence"]
    assert str(item["attributes"]["revision"]) == "2026"


def test_conflicting_explicit_and_discovered_category_quarantines_url(discovered_source):
    discovered_source.config["urls"] = [
        {"url": discovered_source.base_url + "/product/1", "category": "phone"}
    ]
    discovered_source.config["discovery"]["catalogs"] = [
        {"url": discovered_source.base_url + "/catalog", "category": "tablet"}
    ]
    Category.objects.create(slug="tablet", name="Tablet")
    result = crawl_source(discovered_source)
    assert result["status"] == "partial" and result["processed"] == 1
    assert not RetailerProductPage.objects.filter(external_id="sku-1").exists()


def test_combined_explicit_discovery_urls_share_product_budget(discovered_source, shop_server):
    origin, routes, requests = shop_server
    for number in (3, 4):
        routes[f"/product/{number}"] = routes["/product/1"]
    discovered_source.config["urls"] = [origin + "/product/3", origin + "/product/4"]
    discovered_source.config["discovery"]["max_products"] = 3
    result = crawl_source(discovered_source)
    assert result["status"] == "partial"
    assert result["coverage"]["product_urls"] == result["coverage"]["fetched_product_pages"] == 3
    assert result["coverage"]["truncated"] is True
    assert sum(path.startswith("/product/") for path in requests) == 3


@pytest.mark.parametrize("mode", ["success", "partial", "dry_run"])
def test_parser_upgrade_retires_only_verified_legacy_pages_preserving_history(
    discovered_source, shop_server, mode
):
    origin, routes, _ = shop_server
    record = {
        "external_id": "sku-1",
        "url": origin + "/product/1",
        "title": "Legacy phone",
        "category": "phone",
        "brand": "Samsung",
        "model": "S1",
        "_parser_version": "jsonld-1",
        "attributes": {"storage_gb": 256, "ram_gb": 8, "package": "single"},
        "variants": [
            {"external_id": "sku-1", "price": 1000, "currency": "IRT", "availability": "in_stock"}
        ],
    }
    legacy = ingest_record(discovered_source, record)[0]
    legacy.human_verified = True
    legacy.save(update_fields=["human_verified"])
    unvisited = ingest_record(
        discovered_source, {**record, "external_id": "unvisited", "url": origin + "/unvisited"}
    )[0]
    offer = legacy.offers.get()
    history = list(offer.observations.values())
    if mode == "partial":
        routes["/product/2"] = (200, "text/html", "broken")
    result = crawl_source(discovered_source, dry_run=mode == "dry_run")
    legacy.refresh_from_db()
    unvisited.refresh_from_db()
    offer.refresh_from_db()
    assert legacy.is_current is (mode != "success")
    assert legacy.human_verified is True
    assert unvisited.is_current is True
    assert list(offer.observations.values()) == history
    if mode == "success":
        assert offer.availability == "discontinued"
        assert result["coverage"]["legacy_variant_ids_retired"] == [legacy.pk]
        again = crawl_source(discovered_source)
        assert again["coverage"]["legacy_variant_ids_retired"] == []
        assert again["new_variant_ids"] == []
    else:
        assert offer.availability == "in_stock"
