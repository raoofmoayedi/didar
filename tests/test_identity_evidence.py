"""Selected source facts must survive strict-enrichment and immutable replay."""

import json
from copy import deepcopy
from datetime import timedelta

import pytest
from django.utils import timezone

from catalog.models import Category, PageSnapshot, PriceObservation, Source, Store
from catalog.profiles import EXACT_CONTRACT, identity_key
from ingestion.crawlers import JSONLDCrawler
from ingestion.identity_evidence import (
    description_claims,
    property_claims,
    selected_claim,
    source_identity_attributes,
    title_claims,
)
from ingestion.services import ingest_record
from matching.evidence import evidence_snapshot_for_variant, selected_scope_gaps
from matching.services import match_variant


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


def test_properties_are_category_scoped_and_retain_explicit_numeric_units():
    props = [
        {"label": "Screen size (inch)", "value": "6.5"},
        {"label": "نرخ نوسازی تصویر", "value": "120 هرتز"},
        {"label": "حافظه داخلی", "value": "256"},
        {"label": "نوع اتصال", "value": "bluetooth"},
    ]
    claims = property_claims(props, "fixture", category="monitor")
    assert {c["field"] for c in claims} == {"screen_inches", "refresh_hz"}
    size = next(c for c in claims if c["field"] == "screen_inches")
    assert size["raw"] == "6.5" and size["value"] == "6.5 inch"
    assert not property_claims({"حافظه داخلی": "256"}, "fixture", category="phone")


def test_auto_description_extraction_requires_explicit_labels():
    text = "حافظه داخلی: ۲۵۶ گیگابایت\nاین گوشی در برخی نسخه ها رجیستر شده است."
    claims = description_claims("phone", text, "selected.description")
    assert {claim["field"] for claim in claims} == {"storage_gb"}
    assert not description_claims(
        "phone", "حافظه داخلی: ۲۵۶ گیگابایت\n" + "x" * 12001, "oversized.description"
    )


def test_new_selected_text_without_price_change_refreshes_evidence_and_requeues_review(source):
    raw = record()
    variant = ingest_record(source, raw)[0]
    review = match_variant(variant, use_llm=False)
    assert review.status == "pending"
    raw["variants"][0]["_selected_text"] = [
        {"source": "product.description", "text": "این گوشی بدون رجیستری عرضه می‌شود."}
    ]
    updated = ingest_record(source, raw)[0]
    assert updated.pk == variant.pk and updated.identity_hash == variant.identity_hash
    assert updated.status == "unmatched"
    assert PriceObservation.objects.count() == 2
    linked = evidence_snapshot_for_variant(updated)
    assert linked["status"] == "linked"
    assert linked["item"]["_selected_text"] == raw["variants"][0]["_selected_text"]
    ingest_record(source, raw)
    assert PriceObservation.objects.count() == 2


def test_new_selected_text_does_not_reset_deferred_review(source):
    raw = record()
    variant = ingest_record(source, raw)[0]
    review = match_variant(variant, use_llm=False)
    review.status = "deferred"
    review.save(update_fields=["status"])
    raw["variants"][0]["_selected_text"] = [
        {"source": "product.description", "text": "این گوشی با رجیستری عرضه می‌شود."}
    ]
    updated = ingest_record(source, raw)[0]
    assert updated.status == "review"
    assert PriceObservation.objects.count() == 2
    review.refresh_from_db()
    assert review.status == "deferred"


def test_typed_source_normalization_does_not_conflict_with_equivalent_raw_metadata(source):
    raw = record()
    raw["attributes"]["network"] = "GSM / HSPA / LTE / 5G"
    raw["variants"][0]["_selected_identity"] = property_claims(
        {"شبکه های ارتباطی": "GSM / HSPA / LTE / 5G"}, "schema.product.properties", category="phone"
    )
    variant = ingest_record(source, raw)[0]
    assert variant.attributes["network"] == "5g"
    assert "identity_conflicts" not in variant.attributes
    linked = evidence_snapshot_for_variant(variant)
    assert linked["status"] == "linked"
    assert linked["item"]["_identity_evidence"]["network"]["value"] == "5g"


def test_explicit_equivalent_packaging_labels_normalize_without_guesses(source):
    raw = record()
    raw["attributes"]["package"] = "استاندارد"
    raw["variants"][0]["_selected_identity"] = property_claims(
        {"نوع بسته بندی": "استاندارد"}, "selected.properties", category="phone"
    ) + title_claims("phone", "Phone standard retail package", "selected.title")
    variant = ingest_record(source, raw)[0]
    assert variant.attributes["package"] == "standard"
    assert "identity_conflicts" not in variant.attributes
    assert not title_claims("phone", "Phone with box photo", "selected.title")


def test_historical_color_identity_policy_replay_remains_unchanged():
    raw = record("clothing")
    item = raw["variants"][0]
    item["_selected_claim_policy"] = "typed-v3"
    item["_selected_identity"] = [selected_claim("colorway", "black", "old.selected.color")]
    attrs, evidence = source_identity_attributes("clothing", raw, item, enrich=True)
    assert attrs["colorway"] == "black"
    assert evidence["colorway"]["value"] == "black"


def test_conflicting_clothing_offer_and_identity_color_is_unconfirmed(source):
    raw = record("clothing")
    item = raw["variants"][0]
    item.update(
        color="سفید", image_url="https://shop.example/white.jpg", _image_color_confirmed=True
    )
    item["_selected_identity"] = [selected_claim("colorway", "black", "selected.color")]
    variant = ingest_record(source, raw)[0]
    assert "colorway" not in variant.attributes
    assert "colorway" in variant.attributes["identity_conflicts"]
    assert variant.offers.get().color == "" and not variant.image_color_confirmed
    assert (
        evidence_snapshot_for_variant(variant)["item"]["_identity_evidence"]["colorway"]["status"]
        == "conflict"
    )


def test_same_price_color_photo_update_gets_fresh_observation_link(source):
    raw = record()
    item = raw["variants"][0]
    item.update(
        color="black", image_url="https://shop.example/first.jpg", _image_color_confirmed=True
    )
    variant = ingest_record(source, raw, observed_at=timezone.now() - timedelta(seconds=1))[0]
    item["image_url"] = "https://shop.example/second.jpg"
    updated = ingest_record(source, raw)[0]
    assert updated.pk == variant.pk and updated.image_color_confirmed
    assert updated.offers.get().color == "مشکی"
    assert PriceObservation.objects.count() == 2
    assert evidence_snapshot_for_variant(updated)["item"]["image_url"] == item["image_url"]


def test_ingestion_withdraws_color_confidence_for_shared_photo(source):
    raw = record()
    item = raw["variants"][0]
    item.update(
        color="black", image_url="https://shop.example/shared.jpg", _image_color_confirmed=True
    )
    raw["variants"].append({**item, "external_id": "white", "color": "white"})
    variants = ingest_record(source, raw)
    assert all(not variant.image_color_confirmed for variant in variants)
    assert all(
        evidence_snapshot_for_variant(variant)["item"]["_image_color_verification"]
        == "shared_image_across_colors"
        for variant in variants
    )
