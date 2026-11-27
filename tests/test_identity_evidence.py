"""Selected source facts must survive strict-enrichment and immutable replay."""

import json
from copy import deepcopy
from datetime import timedelta

import pytest
from django.utils import timezone

from catalog.models import Category, PageSnapshot, PriceObservation, Source, Store
from catalog.profiles import EXACT_CONTRACT, identity_key
from ingestion.crawlers import JSONLDCrawler
from ingestion.identity_evidence import selected_claim, title_claims
from ingestion.services import ingest_record
from matching.evidence import evidence_snapshot_for_variant, selected_scope_gaps


@pytest.fixture
def source(db):
    Category.objects.create(slug="phone", name="Phone")
    Category.objects.create(slug="clothing", name="Clothing")
    store = Store.objects.create(
        slug="exact-evidence", name="Evidence", website="https://shop.example"
    )
    return Source.objects.create(
        key="exact-evidence", store=store, base_url=store.website, adapter="jsonld"
    )


def record(category="phone"):
    return {
        "external_id": "page",
        "url": "https://shop.example/product/page",
        "title": "Product",
        "category": category,
        "brand": "Example",
        "model": "A21",
        "attributes": {"storage_gb": 256}
        if category == "phone"
        else {"size": "L", "garment_type": "تیشرت"},
        "variants": [
            {"external_id": "one", "price": 1000, "currency": "IRT", "availability": "in_stock"}
        ],
    }


def test_observed_registration_changes_identity_and_preserves_legacy_history(source):
    raw = record()
    old = ingest_record(source, raw, observed_at=timezone.now() - timedelta(minutes=1))[0]
    assert old.attributes.get("identity_contract") is None
    assert PageSnapshot.objects.get().raw_data == raw
    changed = deepcopy(raw)
    changed["variants"][0]["_selected_identity"] = [
        selected_claim("registration", "unregistered", "schema.offer.registration"),
        *title_claims("phone", "iPhone 17 Pro Not Active", "schema.product.name"),
    ]
    new = ingest_record(source, changed)[0]
    assert new.pk != old.pk and new.revision == 2
    assert new.attributes["identity_contract"] == EXACT_CONTRACT
    assert new.attributes["registration"] == "unregistered"
    assert new.attributes["activation"] == "not_active"
    assert new.offers.get().registration == "unregistered"
    old.refresh_from_db()
    assert not old.is_current and old.offers.get().availability == "discontinued"
    assert evidence_snapshot_for_variant(old)["item"] == raw["variants"][0]
    linked = evidence_snapshot_for_variant(new)
    assert linked["status"] == "linked"
    assert linked["item"]["_identity_evidence"]["registration"]["value"] == "unregistered"
    assert linked["item"]["_identity_contract"] == EXACT_CONTRACT
    assert "_identity_contract" not in changed["variants"][0]


def test_marker_without_new_discriminator_does_not_rekey_and_gets_fresh_evidence(source):
    raw = record("clothing")
    old = ingest_record(source, raw, observed_at=timezone.now() - timedelta(minutes=1))[0]
    raw["variants"][0]["_selected_identity"] = [
        selected_claim("size", "L", "woocommerce.option.size")
    ]
    new = ingest_record(source, raw)[0]
    assert new.pk == old.pk and new.identity_hash == old.identity_hash
    assert new.attributes["identity_contract"] == EXACT_CONTRACT
    assert PriceObservation.objects.count() == 2
    assert evidence_snapshot_for_variant(new)["item"]["_identity_evidence"]["size"]["value"] == "l"
    ingest_record(source, raw)
    assert PriceObservation.objects.count() == 2


def test_conflicting_registration_is_unknown_and_retains_both_claims(source):
    raw = record()
    raw["variants"][0]["registration"] = "registered"
    raw["variants"][0]["_selected_identity"] = [
        selected_claim("registration", "registered", "schema.product.registration"),
        selected_claim("registration", "unregistered", "schema.offer.registration"),
    ]
    variant = ingest_record(source, raw)[0]
    assert "registration" not in variant.attributes
    assert variant.attributes["identity_conflicts"] == ["registration"]
    assert variant.offers.get().registration == "unknown"
    evidence = evidence_snapshot_for_variant(variant)["item"]["_identity_evidence"]["registration"]
    assert evidence["status"] == "conflict"
    assert {o["normalized"] for o in evidence["observations"]} == {"registered", "unregistered"}


def test_schema_group_identifiers_do_not_leak_into_another_selected_sku(source):
    def child(sku, **fields):
        return {
            "@type": "Product",
            "name": "iPhone 17 Pro",
            "model": "iPhone 17 Pro",
            "brand": "Apple",
            "sku": sku,
            "offers": {"@type": "Offer", "price": 1000, "priceCurrency": "IRT"},
            **fields,
        }

    product = {
        "@type": "ProductGroup",
        "name": "Phone group",
        "productGroupID": "group",
        "gtin13": "4006381333931",
        "registration": "registered",
        "additionalProperty": [{"name": "package", "value": "standard"}],
        "hasVariant": [child("a", gtin13="5012345678900", registration="unregistered"), child("b")],
    }
    html = '<script type="application/ld+json">' + json.dumps(product) + "</script>"
    raw = next(
        JSONLDCrawler(source).parse_html(
            html, "https://shop.example/product/group", {"category": "phone"}
        )
    )
    variants = ingest_record(source, raw)
    a, b = variants
    assert a.attributes["registration"] == "unregistered"
    assert a.attributes["gtin"] == "05012345678900"
    assert "registration" not in b.attributes and "gtin" not in b.attributes
    assert b.attributes.get("identity_contract") is None
    assert a.offers.get().registration == "unregistered"
    assert b.offers.get().registration == "unknown"
    for variant in variants:
        assert evidence_snapshot_for_variant(variant)["status"] == "linked"
    assert "package" in selected_scope_gaps(a, evidence_snapshot_for_variant(a)["item"])


def test_generic_selected_fields_can_certify_all_present_identity_attributes(source):
    product = {
        "@type": "Product",
        "sku": "local-id",
        "name": "Phone A21",
        "brand": "Example",
        "model": "A21",
        "registration": "registered",
        "simConfiguration": "dual_sim",
        "additionalProperty": [
            {"name": "storage_gb", "value": 256},
            {"name": "ram_gb", "value": 8},
            {"name": "network", "value": "5g"},
            {"name": "package", "value": "standard"},
        ],
        "offers": {"@type": "Offer", "price": 1000, "priceCurrency": "IRT"},
    }
    html = '<script type="application/ld+json">' + json.dumps(product) + "</script>"
    raw = next(
        JSONLDCrawler(source).parse_html(
            html, "https://shop.example/product/a21", {"category": "phone"}
        )
    )
    variant = ingest_record(source, raw)[0]
    item = evidence_snapshot_for_variant(variant)["item"]
    assert item["_selected_entity"]["model"] == "A21"
    assert selected_scope_gaps(variant, item) == []


def test_invalid_gtin_is_raw_evidence_only_and_local_sku_never_used(source):
    raw = record()
    raw["variants"][0]["_selected_identity"] = [
        selected_claim("gtin", "12345", "schema.product.gtin")
    ]
    variant = ingest_record(source, raw)[0]
    assert "gtin" not in variant.attributes and "identity_contract" not in variant.attributes
    assert variant.identity_hash == identity_key("phone", "Example", "A21", {"storage_gb": 256})
    assert evidence_snapshot_for_variant(variant)["item"]["_selected_identity"][0]["raw"] == "12345"
