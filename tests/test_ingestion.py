import copy
import json
import socket
from datetime import timedelta
from decimal import Decimal
from email.message import Message
from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
from django.apps import apps
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from catalog.models import (
    CatalogProduct,
    Category,
    CrawlRun,
    Offer,
    PageSnapshot,
    PriceRecord,
    RetailerProductPage,
    RetailerVariant,
    Source,
    Store,
)
from ingestion.crawlers import JSONLDCrawler
from ingestion.http import CrawlError, SafeHTTPClient, validate_source_url
from ingestion.money import RecordError, parse_money, price_terms
from ingestion.services import crawl_source, ingest_record
from ingestion.tasks import crawl_due_sources, crawl_source_task


@pytest.fixture
def source(db):
    Category.objects.get_or_create(slug="phone", defaults={"name": "موبایل"})
    store = Store.objects.create(
        slug="test-store", name="فروشگاه آزمایشی", website="https://shop.example"
    )
    return Source.objects.create(
        key="test-source",
        store=store,
        base_url="https://shop.example",
        adapter="inline",
    )


@pytest.fixture
def record():
    return {
        "external_id": "page-1",
        "url": "https://shop.example/product/1",
        "title": "Samsung Galaxy S24 256GB",
        "category": "phone",
        "brand": "Samsung",
        "model": "Galaxy S24",
        "attributes": {"storage_gb": 256, "ram_gb": 8, "package": "single"},
        "variants": [
            {
                "external_id": "sku-black",
                "color": "black",
                "price": "۵۰٬۰۰۰٬۰۰۰",
                "currency": "IRT",
                "availability": "in_stock",
                "registration": "registered",
            },
            {
                "external_id": "sku-blue",
                "color": "blue",
                "price": "۵۲۰٬۰۰۰٬۰۰۰",
                "currency": "IRR",
                "availability": "in_stock",
                "registration": "registered",
            },
        ],
    }


@pytest.mark.django_db
def test_marketplace_merchant_survives_ingestion_without_changing_store_origin(source, record):
    record["variants"][0]["marketplace_seller"] = "Independent shop"
    variants = ingest_record(source, record)
    first = variants[0].offers.get()
    assert first.merchant_name == "Independent shop"
    assert first.seller_id == source.store_id
    assert first.display_seller == "Independent shop"
    assert first.variant.page.source_id == source.pk
    assert variants[1].offers.get().display_seller == source.store.name


@pytest.mark.django_db
def test_marketplace_backfill_preserves_observation_time_and_history(source, record):
    import importlib
    from types import SimpleNamespace

    from django.db import connection

    source.adapter = "technolife"
    source.save()
    record["variants"][0]["marketplace_seller"] = "Evidence shop"
    variants = ingest_record(source, record)
    offer = variants[0].offers.get()
    seen, count = offer.last_seen_at, PriceRecord.objects.count()
    Offer.objects.filter(pk=offer.pk).update(merchant_name="")
    migration = importlib.import_module("catalog.migrations.0007_offer_merchant_name")
    # The historical migration still uses its original model names.
    historical_models = SimpleNamespace(
        get_model=lambda label, name: apps.get_model(
            label, {"ProductPage": "RetailerProductPage"}.get(name, name)
        )
    )
    migration.restore_merchant_names(historical_models, SimpleNamespace(connection=connection))
    offer.refresh_from_db()
    assert offer.merchant_name == "Evidence shop"
    assert offer.last_seen_at == seen and PriceRecord.objects.count() == count


@pytest.mark.parametrize(
    ("amount", "currency", "expected"),
    [
        ("۱۲۳٬۴۵۶ تومان", "IRT", 123456),
        ("١٢٣٤٥٦٠ ریال", "IRR", 123456),
        ("1,234,560", "irr", 123456),
        (Decimal("12345.0"), "تومان", 12345),
        ("9007199254740993", "IRT", 9007199254740993),
        (None, None, None),
    ],
)
def test_exact_currency_conversion(amount, currency, expected):
    assert parse_money(amount, currency) == expected


@pytest.mark.parametrize(
    ("amount", "currency"),
    [
        ("125", "IRR"),
        ("12.5", "IRT"),
        ("-100", "IRT"),
        ("1,23", "IRT"),
        ("12 million", "IRT"),
        ("۱۲۰ ریال", "IRT"),
        ("123", None),
        ("100", "USD"),
        (True, "IRT"),
        ("NaN", "IRT"),
    ],
)
def test_ambiguous_prices_are_rejected(amount, currency):
    with pytest.raises(RecordError):
        parse_money(amount, currency)


@pytest.mark.parametrize(
    ("value", "kind", "expected"),
    [
        ("100000", "installment", (100000, "installment")),
        ("ماهی ۱۰۰٬۰۰۰ قسط", "cash", (None, "installment")),
        ("تماس بگیرید", "cash", (None, "negotiable")),
        ("123", "negotiable", (None, "negotiable")),
        (None, "cash", (None, "unknown")),
        ("0", "cash", (None, "unknown")),
    ],
)
def test_payment_terms_are_not_promoted_to_cash(value, kind, expected):
    assert price_terms(value, "IRT", kind) == expected


@pytest.mark.parametrize("kind", ["unknown", "installment"])
@pytest.mark.parametrize(
    ("value", "currency", "expected"),
    [
        ("۱٬۲۳۴٬۵۶۰ ریال", "IRR", 123456),
        ("۱۲۳٬۴۵۶ تومان", "IRT", 123456),
        ("100000", None, None),
        ("100000", "USD", None),
        ("۱۲۳ ریال", "IRT", None),
        ("125", "IRR", None),
        ("12.5", "IRT", None),
        ("1,23", "IRT", None),
        ("-100", "IRT", None),
        ("0", "IRT", None),
        (None, "IRT", None),
        (True, "IRT", None),
        ("100000 per month", "IRT", None),
        ("9223372036854775808", "IRT", None),
    ],
)
def test_noncash_quotes_require_an_exact_positive_amount_and_explicit_currency(
    value, currency, expected, kind
):
    assert price_terms(value, currency, kind) == (expected, kind)


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["unknown", "installment"])
def test_observed_noncash_amount_survives_without_entering_comparison_or_cash_history(
    source, record, kind
):
    from catalog.services.pricing import eligible_offers, price_history, price_summary

    record["variants"] = [record["variants"][0]]
    record["variants"][0].update(price_kind=kind, condition="new")
    observed_at = timezone.now() - timedelta(minutes=1)
    variant = ingest_record(source, record, observed_at=observed_at)[0]
    product = CatalogProduct.objects.create(
        category=variant.category,
        title=variant.title,
        brand=variant.brand,
        model=variant.model,
        attributes=variant.attributes,
        identity_key=variant.identity_hash,
    )
    variant.product = product
    variant.save(update_fields=["product"])
    offer = variant.offers.get()
    observation = offer.observations.get()
    assert offer.price_toman == observation.price_toman == 50000000
    assert offer.price_kind == observation.conditions["price_kind"] == kind
    assert observation.observed_at == observed_at
    assert not eligible_offers(product).exists()
    assert price_summary(product)["min_price"] is None
    assert list(price_history(product)) == []

    record["variants"][0]["price_kind"] = "cash"
    ingest_record(source, record, observed_at=observed_at + timedelta(seconds=1))
    offer.refresh_from_db()
    observation.refresh_from_db()
    assert offer.price_kind == "cash" and offer.price_toman == 50000000
    assert eligible_offers(product).get().pk == offer.pk
    assert offer.observations.count() == 2
    assert observation.conditions["price_kind"] == kind
    assert observation.price_toman == 50000000


@pytest.mark.django_db
def test_variants_raw_snapshot_and_observation(source, record):
    variants = ingest_record(source, record)
    assert len(variants) == 2
    assert variants[0].pk != variants[1].pk
    assert list(Offer.objects.order_by("pk").values_list("price_toman", flat=True)) == [
        50000000,
        52000000,
    ]
    assert PageSnapshot.objects.get().raw_data == record
    assert PriceRecord.objects.count() == 2
    assert PriceRecord.objects.first().conditions["registration"] == "registered"
    assert RetailerVariant.objects.filter(product__isnull=True, status="unmatched").count() == 2


@pytest.mark.django_db
def test_repeated_observation_is_idempotent_and_refreshes_last_seen(source, record):
    initial = timezone.now() - timedelta(days=1)
    variants = ingest_record(source, record, observed_at=initial)
    ingest_record(source, record, observed_at=initial)
    assert PriceRecord.objects.count() == 2
    assert PageSnapshot.objects.count() == 1
    ingest_record(source, record)
    assert PriceRecord.objects.count() == 2
    assert Offer.objects.get(variant=variants[0]).last_seen_at > initial
    assert RetailerProductPage.objects.get().last_seen_at > initial


@pytest.mark.django_db
def test_price_change_preserves_manual_match_and_a_b_a_history(source, record):
    variant = ingest_record(source, record)[0]
    product = CatalogProduct.objects.create(
        category=variant.category,
        title=variant.title,
        brand=variant.brand,
        model=variant.model,
        attributes=variant.attributes,
        identity_key=variant.identity_hash,
    )
    variant.product = product
    variant.status = "matched"
    variant.human_verified = True
    variant.save()
    first_observation = variant.offers.get().observations.get()
    updated = copy.deepcopy(record)
    updated["variants"][0]["price"] = "49000000"
    second = ingest_record(source, updated)[0]
    third = ingest_record(source, record)[0]
    assert third.pk == second.pk == variant.pk
    third.refresh_from_db()
    assert third.product == product and third.human_verified and third.status == "matched"
    assert list(third.offers.get().observations.values_list("price_toman", flat=True)) == [
        50000000,
        49000000,
        50000000,
    ]
    first_observation.refresh_from_db()
    assert first_observation.price_toman == 50000000


@pytest.mark.django_db
def test_reused_page_url_creates_fresh_unmatched_revision(source, record):
    old = ingest_record(source, record)[0]
    product = CatalogProduct.objects.create(
        category=old.category,
        title=old.title,
        brand=old.brand,
        model=old.model,
        attributes=old.attributes,
        identity_key=old.identity_hash,
    )
    old.product = product
    old.status = "matched"
    old.human_verified = True
    old.save()
    changed = copy.deepcopy(record)
    changed["model"] = "Galaxy S25"
    fresh = ingest_record(
        source, changed, observed_at=old.offers.get().last_seen_at + timedelta(microseconds=1)
    )[0]
    old.refresh_from_db()
    assert fresh.pk != old.pk and fresh.revision == 2 and fresh.is_current
    assert fresh.product_id is None and not fresh.human_verified and fresh.status == "unmatched"
    assert old.product_id == product.pk and not old.is_current
    assert old.offers.get().availability == "discontinued"
    assert old.offers.get().observations.count() == 1
    assert fresh.offers.get().observations.count() == 1


@pytest.mark.django_db
def test_bad_variant_rolls_back_entire_page(source, record):
    record["variants"][1]["price"] = "invalid"
    with pytest.raises(RecordError):
        ingest_record(source, record)
    assert not RetailerProductPage.objects.exists()
    assert not Offer.objects.exists()


@pytest.mark.django_db
def test_missing_price_is_kept_as_unknown_not_a_cash_offer(source, record):
    record["variants"][0]["price"] = None
    record["variants"][1]["price_kind"] = "installment"
    variants = ingest_record(source, record)
    assert variants[0].offers.get().price_toman is None
    assert variants[0].offers.get().price_kind == "unknown"
    assert variants[1].offers.get().price_toman == 52000000
    assert variants[1].offers.get().price_kind == "installment"


@pytest.mark.django_db
def test_dry_run_writes_nothing_in_any_model(source, record):
    source.config = {"records": [record]}
    source.save()
    before = {model._meta.label: model.objects.count() for model in apps.get_models()}
    original_due = source.next_crawl_at
    preview = ingest_record(source, record, dry_run=True)
    with patch("matching.tasks.match_pending_variants.delay") as dispatch:
        summary = crawl_source(source, dry_run=True)
    dispatch.assert_not_called()
    assert len(preview) == 2 and all(item.pk is None for item in preview)
    assert summary["status"] == "success" and summary["processed"] == 1
    assert {model._meta.label: model.objects.count() for model in apps.get_models()} == before
    source.refresh_from_db()
    assert source.next_crawl_at == original_due and source.last_crawled_at is None
    assert summary["variant_ids"] == [] and summary["new_variant_ids"] == []


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("category", "connectivity", "registration"),
    [
        ("phone", "5g", "unknown"),
        ("tablet", "cellular", "unknown"),
        ("tablet", "", "unknown"),
        ("tablet", "wifi", "not_applicable"),
        ("laptop", "", "not_applicable"),
    ],
)
def test_missing_condition_and_registration_remain_unknown(
    source,
    record,
    category,
    connectivity,
    registration,
):
    Category.objects.get_or_create(slug=category, defaults={"name": category})
    record["category"] = category
    record["attributes"]["connectivity"] = connectivity
    for item in record["variants"]:
        item.pop("registration")
    variants = ingest_record(source, record)
    for variant in variants:
        offer = variant.offers.get()
        assert offer.condition == "unknown"
        assert offer.registration == registration


@pytest.mark.django_db
def test_matching_is_enqueued_after_commit_for_only_current_pending_variants(
    source,
    record,
    django_capture_on_commit_callbacks,
):
    source.config = {"records": [record]}
    source.save()
    with patch("matching.tasks.match_pending_variants.delay") as dispatch:
        with django_capture_on_commit_callbacks(execute=True):
            first = crawl_source_task(source.pk)
            dispatch.assert_not_called()
        assert len(first["new_variant_ids"]) == 2
        dispatch.assert_called_once_with(
            variant_ids=first["variant_ids"],
            limit=2,
        )
        dispatch.reset_mock()
        # A normal import and a dry-run must never enqueue matching.
        second = crawl_source(source)
        crawl_source(source, dry_run=True)
        assert second["variant_ids"] == first["variant_ids"]
        assert second["new_variant_ids"] == []
        dispatch.assert_not_called()
        RetailerVariant.objects.filter(pk=first["variant_ids"][0]).update(human_verified=True)
        RetailerVariant.objects.filter(pk=first["variant_ids"][1]).update(status="review")
        with django_capture_on_commit_callbacks(execute=True):
            crawl_source_task(source.pk)
        dispatch.assert_not_called()


@pytest.mark.django_db
def test_failed_source_leaves_existing_prices_and_records_error(source, record):
    ingest_record(source, record)
    existing = list(Offer.objects.values_list("price_toman", "last_seen_at", "availability"))
    source.adapter = "jsonld"
    source.config = {"urls": [record["url"]], "defaults": {"category": "phone"}}
    source.save()
    with patch(
        "ingestion.crawlers.SafeHTTPClient.get", side_effect=CrawlError("upstream unavailable")
    ):
        summary = crawl_source(source)
    assert summary["status"] == "failed" and summary["failed"] == 1 and summary["processed"] == 0
    assert CrawlRun.objects.get().errors[0]["error"] == "upstream unavailable"
    assert (
        list(Offer.objects.values_list("price_toman", "last_seen_at", "availability")) == existing
    )


@pytest.mark.django_db
def test_partial_run_counters_and_cli_nonzero(source, record):
    bad = {**record, "external_id": "bad", "category": "not-a-category"}
    source.config = {"records": [record, bad]}
    source.save()
    with pytest.raises(CommandError, match="failure"):
        call_command("crawl", source=source.key, stdout=StringIO())
    run = CrawlRun.objects.get()
    assert (run.status, run.discovered, run.processed, run.failed) == ("partial", 2, 1, 1)
    assert Offer.objects.count() == 2


@pytest.mark.django_db
def test_jsonld_product_group_variants_and_graph(source):
    data = {
        "@graph": [
            {
                "@type": "ProductGroup",
                "productGroupID": "group-1",
                "name": "Galaxy S24",
                "brand": {"@type": "Brand", "name": "Samsung"},
                "model": "S24",
                "hasVariant": [
                    {
                        "@type": "Product",
                        "sku": "128",
                        "color": "Black",
                        "additionalProperty": [{"name": "Storage", "value": "128GB"}],
                        "offers": {
                            "@type": "Offer",
                            "price": "100000000",
                            "priceCurrency": "IRR",
                            "availability": "https://schema.org/InStock",
                        },
                    },
                    {
                        "@type": "Product",
                        "sku": "256",
                        "color": "Blue",
                        "additionalProperty": [{"name": "Storage", "value": "256GB"}],
                        "offers": {
                            "@type": "Offer",
                            "price": "12000000",
                            "priceCurrency": "IRT",
                            "availability": "https://schema.org/OutOfStock",
                        },
                    },
                ],
            }
        ]
    }
    html = '<script type="application/ld+json">' + json.dumps(data) + "</script>"
    parsed = list(
        JSONLDCrawler(source).parse_html(
            html,
            "https://shop.example/p/1",
            {"category": "phone"},
            {"Storage": "storage_gb"},
        )
    )
    assert len(parsed) == 1 and len(parsed[0]["variants"]) == 2
    assert parsed[0]["variants"][0]["attributes"]["storage_gb"] == "128GB"
    variants = ingest_record(source, parsed[0])
    assert variants[0].offers.get().price_toman == 10000000
    assert variants[1].offers.get().availability == "out_of_stock"


@pytest.mark.django_db
def test_jsonld_aggregate_low_price_is_not_an_offer(source):
    data = {
        "@type": "Product",
        "name": "Phone",
        "sku": "a",
        "model": "A",
        "offers": {"@type": "AggregateOffer", "lowPrice": 10, "priceCurrency": "IRT"},
    }
    html = '<script type="application/ld+json">' + json.dumps(data) + "</script>"
    record = next(
        JSONLDCrawler(source).parse_html(html, "https://shop.example/a", {"category": "phone"})
    )
    assert ingest_record(source, record)[0].offers.get().price_toman is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/a",
        "http://shop.example/a",
        "https://shop.example:444/a",
        "file:///etc/passwd",
        "https://user:password@shop.example/a",
    ],
)
def test_source_origin_restrictions(source, url):
    with pytest.raises(CrawlError):
        validate_source_url(source, url, resolve=False)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "address", ["127.0.0.1", "10.0.0.3", "169.254.169.254", "::1", "fc00::1", "0.0.0.0"]
)
def test_private_dns_targets_rejected(source, address):
    with patch(
        "ingestion.http.socket.getaddrinfo",
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))],
    ):
        with pytest.raises(CrawlError, match="addresses are forbidden"):
            validate_source_url(source, "https://shop.example/a")
        source.allow_private_hosts = True
        assert validate_source_url(source, "https://shop.example/a")[1] == [address]


def _response(payload=b"<html></html>", status=200, location=None):
    response = MagicMock()
    response.status = status
    response.headers = Message()
    response.headers["Content-Type"] = "text/html; charset=utf-8"
    response.read1.side_effect = [payload, b""]
    response.getheader.side_effect = lambda key, default=None: {
        "Content-Type": "text/html",
        "Location": location,
    }.get(key, default)
    return response


@pytest.mark.django_db
def test_http_pins_validated_address_and_blocks_redirect(source):
    dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]
    with (
        patch("ingestion.http.socket.getaddrinfo", return_value=dns),
        patch("ingestion.http._PinnedHTTPSConnection") as conn,
    ):
        conn.return_value.getresponse.return_value = _response()
        assert SafeHTTPClient(source).get("https://shop.example/a") == "<html></html>"
        assert conn.call_args.args[:3] == ("shop.example", 443, "8.8.8.8")
        assert 0 < conn.call_args.args[3] <= 10.0
        conn.return_value.getresponse.return_value = _response(
            status=302, location="http://169.254.169.254/"
        )
        with pytest.raises(CrawlError, match="same scheme, host and port"):
            SafeHTTPClient(source).get("https://shop.example/a")


@pytest.mark.django_db
def test_http_size_limit_and_retry_bound(source):
    source.config = {"max_response_bytes": 1024, "retries": 2}
    dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]
    with (
        patch("ingestion.http.socket.getaddrinfo", return_value=dns),
        patch("ingestion.http._PinnedHTTPSConnection") as conn,
    ):
        conn.return_value.getresponse.return_value = _response(b"x" * 1025)
        with pytest.raises(CrawlError, match="size limit"):
            SafeHTTPClient(source).get("https://shop.example/a")
        conn.reset_mock()
        conn.return_value.getresponse.side_effect = TimeoutError("timed out")
        with patch("ingestion.http.time.sleep"), pytest.raises(CrawlError, match="3 attempt"):
            SafeHTTPClient(source).get("https://shop.example/a")
        assert conn.call_count == 3


@pytest.mark.django_db
def test_scheduler_due_enabled_only_and_worker_failure(source):
    source.config = {"records": []}
    source.save()
    disabled = Source.objects.create(
        key="disabled",
        store=source.store,
        enabled=False,
        next_crawl_at=timezone.now() - timedelta(days=1),
    )
    with patch("ingestion.tasks.crawl_source_task.delay") as dispatch:
        assert crawl_due_sources()["scheduled"] == [source.pk]
        assert crawl_due_sources()["scheduled"] == []
        source.refresh_from_db()
        dispatch.assert_called_once_with(source.pk, lease_token=source.crawl_lease_token)
        queued_token = source.crawl_lease_token
    disabled.refresh_from_db()
    assert disabled.next_crawl_at < timezone.now()
    source.adapter = "missing-adapter"
    source.save(update_fields=["adapter"])
    with pytest.raises(RuntimeError, match="failed"):
        crawl_source_task(source.pk, lease_token=queued_token)
    assert CrawlRun.objects.get().status == "failed"


@pytest.mark.django_db
def test_backfilled_evidence_does_not_regress_current_metadata_or_stock(source, record):
    latest_time = timezone.now() - timedelta(hours=1)
    record["title"] = "Current descriptive title"
    record["attributes"]["seller_note"] = "current"
    record["image_url"] = "https://shop.example/current.jpg"
    variant = ingest_record(source, record, observed_at=latest_time)[0]
    older = copy.deepcopy(record)
    older["title"] = "Obsolete title"
    older["url"] = "https://shop.example/old-url"
    older["attributes"]["seller_note"] = "obsolete"
    older["image_url"] = "https://shop.example/old.jpg"
    older["variants"][0].update(price=1, availability="out_of_stock")
    returned = ingest_record(source, older, observed_at=latest_time - timedelta(days=1))[0]
    assert returned.pk == variant.pk
    variant.refresh_from_db()
    variant.page.refresh_from_db()
    assert variant.title == variant.page.title == "Current descriptive title"
    assert variant.attributes["seller_note"] == "current"
    assert variant.image_url.endswith("current.jpg")
    assert variant.page.url == record["url"]
    assert variant.offers.get().price_toman == 50_000_000
    assert variant.offers.get().availability == "in_stock"
    assert variant.offers.get().observations.count() == 2


@pytest.mark.django_db
def test_conflicting_same_time_and_future_observations_cannot_replace_prices(source, record):
    timestamp = timezone.now() - timedelta(minutes=1)
    ingest_record(source, record, observed_at=timestamp)
    changed = copy.deepcopy(record)
    changed["variants"][0]["price"] = 1
    with pytest.raises(RecordError, match="same timestamp"):
        ingest_record(source, changed, observed_at=timestamp)
    assert Offer.objects.order_by("pk").first().price_toman == 50_000_000
    assert PageSnapshot.objects.count() == 1
    for dry_run in (False, True):
        with pytest.raises(RecordError, match="future"):
            ingest_record(
                source, changed, observed_at=timezone.now() + timedelta(days=1), dry_run=dry_run
            )
        changed["model"] = "another identity"
        with pytest.raises(RecordError, match="older or simultaneous"):
            ingest_record(source, changed, observed_at=timestamp, dry_run=dry_run)
    assert RetailerVariant.objects.count() == 2


@pytest.mark.django_db
@pytest.mark.parametrize(
    "catalog_image,refresh",
    [
        ("https://shop.example/old.jpg", True),
        ("", True),
        ("https://another-store.example/curated.jpg", False),
    ],
)
def test_recrawl_refreshes_only_source_owned_catalog_photo(source, record, catalog_image, refresh):
    record["image_url"] = "https://shop.example/old.jpg"
    variants = ingest_record(source, record)
    product = CatalogProduct.objects.create(
        category=variants[0].category,
        title=record["title"],
        brand="samsung",
        model="galaxy s24",
        identity_key="image-refresh",
        image_url=catalog_image,
    )
    for variant in variants:
        variant.product = product
        variant.save(update_fields=["product"])
    record["image_url"] = "https://shop.example/full-product.jpg"
    ingest_record(source, record)
    product.refresh_from_db()
    assert product.image_url == (record["image_url"] if refresh else catalog_image)


@pytest.mark.django_db
@pytest.mark.parametrize("change", ["backfill", "blank", "identity"])
def test_recrawl_does_not_erase_or_regress_catalog_photo(source, record, change):
    timestamp = timezone.now() - timedelta(hours=1)
    record["image_url"] = "https://shop.example/current.jpg"
    variant = ingest_record(source, record, observed_at=timestamp)[0]
    product = CatalogProduct.objects.create(
        category=variant.category,
        title=record["title"],
        brand="samsung",
        model="galaxy s24",
        identity_key="preserved-image",
        image_url=record["image_url"],
    )
    variant.product = product
    variant.save(update_fields=["product"])
    record["image_url"] = "https://shop.example/replacement.jpg"
    observed_at = timezone.now()
    if change == "backfill":
        observed_at = timestamp - timedelta(days=1)
    elif change == "blank":
        record["image_url"] = ""
    else:
        record["model"] = "galaxy s25"
    ingest_record(source, record, observed_at=observed_at)
    product.refresh_from_db()
    assert product.image_url == "https://shop.example/current.jpg"
