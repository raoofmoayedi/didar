"""Selected source facts must survive strict-enrichment and immutable replay."""

import json
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from catalog.models import Category, PageSnapshot, PriceObservation, Source, Store
from catalog.profiles import EXACT_CONTRACT, identity_key
from ingestion.crawlers import JSONLDCrawler
from ingestion.identity_evidence import (
    PUBLIC_IDENTITY_SCOPE,
    description_claims,
    property_claims,
    selected_claim,
    source_identity_attributes,
    title_claims,
)
from ingestion.services import ingest_record
from matching.evidence import evidence_snapshot_for_variant, selected_scope_gaps
from matching.services import match_variant


def test_legacy_color_only_identity_can_be_certified_without_assuming_other_options():
    attrs = {
        "ram_gb": 8,
        "storage_gb": 256,
        "source_identity": {"adapter": "farnaa", "version": 1, "model_raw": "Samsung A56"},
    }
    v = SimpleNamespace(
        brand="samsung",
        model="a56",
        title="Samsung A56",
        attributes=attrs,
        category=SimpleNamespace(slug="phone"),
        page=SimpleNamespace(source=SimpleNamespace(adapter="farnaa")),
    )
    proof = {
        name: {"status": "observed", "value": value}
        for name, value in (
            ("ram_gb", 8),
            ("storage_gb", 256),
        )
    }

    def option(pk, color):
        return {
            "external_id": pk,
            "color": color,
            "_identity_evidence": deepcopy(proof),
            "_color_evidence": {
                "status": "observed",
                "value": color,
                "observations": [{"source": "variants.ProductOption", "normalized": color}],
            },
        }

    raw = {
        "brand": v.brand,
        "model": v.model,
        "title": v.title,
        "_variants_complete": True,
        "_identity_source_scope": PUBLIC_IDENTITY_SCOPE,
        "_retailer_evidence": {
            "model": "Samsung A56",
            "field_evidence": {
                "model": {"status": "observed", "value": "a56"},
            },
        },
        "variants": [option("1", "white"), option("2", "black")],
    }
    assert selected_scope_gaps(v, raw["variants"][0], raw) == []
    raw["variants"][1]["_identity_evidence"]["storage_gb"]["value"] = 128
    assert selected_scope_gaps(v, raw["variants"][0], raw) == ["brand", "model"]
    raw["variants"][1]["_identity_evidence"]["storage_gb"]["value"] = 256
    raw["_retailer_evidence"]["shared_color_entity"] = False
    assert selected_scope_gaps(v, raw["variants"][0], raw) == ["brand", "model"]


def test_missing_case_size_proof_recovered_only_from_selected_matching_title():
    v = SimpleNamespace(
        brand="apple",
        model="watch series 11",
        title="Apple Watch Series 11 46 mm",
        attributes={"case_mm": 46},
        category=SimpleNamespace(slug="watch"),
    )
    item = {"_selected_entity": {"brand": v.brand, "model": v.model, "source": "retailer.product"}}
    raw = {"title": v.title}
    assert selected_scope_gaps(v, item, raw) == []
    assert selected_scope_gaps(v, item, {"title": "Apple Watch 42 mm"}) == ["case_mm"]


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


def test_public_selected_text_is_extracted_deterministically_on_new_observation(source):
    raw = record()
    raw["attributes"] = {}
    item = raw["variants"][0]
    item["_selected_entity"] = {
        "brand": "Example",
        "model": "A21",
        "source": "schema.product",
    }
    item["_selected_properties"] = [
        {"label": "RAM", "value": "8 GB", "source": "schema.product.ram"},
        {"label": "network", "value": "5g", "source": "schema.product.network"},
        {"label": "sim_configuration", "value": "dual_physical", "source": "schema.product.sim"},
        {
            "label": "اقلام همراه",
            "value": "کابل USB-C، آداپتور 20W",
            "source": "schema.product.box",
        },
    ]
    text = "حافظه داخلی این دستگاه ۲۵۶ گیگابایت است.\nاین گوشی بدون رجیستری عرضه می‌شود."
    item["_selected_text"] = [{"text": text, "source": "schema.product.description"}]
    older = ingest_record(source, raw)[0]
    old_hash = older.identity_hash
    old_snapshot = PageSnapshot.objects.get(page=older.page)
    review = match_variant(older, use_llm=True)
    assert review.evidence["deterministic_recovery"]["fields"]["storage_gb"] == 256
    assert "registration" not in review.evidence["missing"]
    assert "registration" not in review.evidence["deterministic_recovery"]["fields"]
    assert "registration" not in older.attributes

    raw["_identity_source_scope"] = PUBLIC_IDENTITY_SCOPE
    current = ingest_record(source, raw)[0]
    older.refresh_from_db()
    assert not older.is_current and older.identity_hash == old_hash
    assert current.revision == older.revision + 1
    assert current.attributes["storage_gb"] == 256
    assert current.attributes["registration"] == "unregistered"
    assert current.attributes["ram_gb"] == 8
    assert current.offers.get().registration == "unregistered"
    assert "package_signature" in current.attributes and "package" not in current.attributes
    linked = evidence_snapshot_for_variant(current)
    assert linked["status"] == "linked"
    assert not selected_scope_gaps(current, linked["item"])
    assert linked["item"]["_deterministic_fact_policy"] == "selected-facts-v1"
    claims = linked["item"]["_identity_evidence"]
    assert any("بدون رجیستری" in row["raw"] for row in claims["registration"]["observations"])
    assert "_deterministic_fact_policy" not in old_snapshot.raw_data["variants"][0]
    from matching.exact_catalog import _source_proof, exact_identity_for

    assert exact_identity_for(current).eligible
    assert _source_proof(current)["package_basis"] == "contents"


@pytest.mark.parametrize(
    "description",
    [
        "اگر حافظه داخلی این دستگاه ۲۵۶ گیگابایت است با فروشنده تماس بگیرید.",
        "Storage is not 256 GB.",
        "حافظه داخلی این دستگاه ۱۲۸ یا ۲۵۶ گیگابایت است.",
        "این گوشی ممکن است بدون رجیستری عرضه شود.",
    ],
)
def test_deterministic_text_does_not_guess_conditional_or_negated_values(source, description):
    raw = record()
    raw["attributes"] = {}
    raw["_identity_source_scope"] = PUBLIC_IDENTITY_SCOPE
    raw["variants"][0]["_selected_text"] = [
        {"text": description, "source": "schema.product.description"}
    ]
    current = ingest_record(source, raw)[0]
    assert "storage_gb" not in current.attributes
    assert "registration" not in current.attributes


def test_deterministic_text_supports_explicit_negative_registry_status(source):
    raw = record()
    raw["_identity_source_scope"] = PUBLIC_IDENTITY_SCOPE
    raw["variants"][0]["_selected_text"] = [
        {"text": "This phone is not registered.", "source": "schema.product.description"}
    ]
    current = ingest_record(source, raw)[0]
    assert current.attributes["registration"] == "unregistered"
    assert current.offers.get().registration == "unregistered"


def test_equivalent_package_lists_canonicalize_only_new_selected_observations(source):
    raw = record()
    raw["_identity_source_scope"] = PUBLIC_IDENTITY_SCOPE
    item = raw["variants"][0]
    item["_selected_identity"] = [
        selected_claim("package_signature", "adapter, cable", "schema.box")
    ]
    item["_selected_properties"] = [
        {"label": "اقلام همراه", "value": "cable / adapter", "source": "dom.box"}
    ]
    first = ingest_record(source, raw)[0]
    assert first.attributes["package_signature"] == "adapter | cable"
    assert "package_signature" not in first.attributes.get("identity_conflicts", [])
    old_hash = first.identity_hash
    item["_selected_identity"] = [
        selected_claim("package_signature", "cable, adapter", "schema.box")
    ]
    later = ingest_record(source, raw)[0]
    assert later.pk == first.pk and later.identity_hash == old_hash
    assert evidence_snapshot_for_variant(later)["status"] == "linked"


def test_conflicting_text_claims_are_quarantined_not_chosen_by_order(source):
    raw = record()
    raw["attributes"] = {}
    raw["_identity_source_scope"] = PUBLIC_IDENTITY_SCOPE
    raw["variants"][0]["_selected_text"] = [
        {
            "text": "حافظه داخلی این دستگاه ۱۲۸ گیگابایت است.\nحافظه داخلی این دستگاه ۲۵۶ گیگابایت است.",
            "source": "schema.product.description",
        }
    ]
    current = ingest_record(source, raw)[0]
    assert "storage_gb" not in current.attributes
    assert "storage_gb" in current.attributes["identity_conflicts"]
    assert match_variant(current).reason == "exact_identity_incomplete"


def test_unresolved_selected_options_do_not_promote_raw_description(source):
    raw = record()
    raw["attributes"] = {}
    raw["_identity_source_scope"] = PUBLIC_IDENTITY_SCOPE
    raw["variants"][0].update(
        _selected_entity={"source": "schema.product", "unresolved_options": True},
        _selected_text=[
            {
                "text": "حافظه داخلی این دستگاه ۲۵۶ گیگابایت است.",
                "source": "schema.product.description",
            }
        ],
    )
    current = ingest_record(source, raw)[0]
    assert "storage_gb" not in current.attributes


def test_trusted_retailer_cannot_use_inherited_package_identifier_as_selected_proof(source):
    source.adapter = "farnaa"
    source.config = {"allow_structured_identity": True}
    source.save(update_fields=["adapter", "config"])
    raw = record()
    raw["attributes"] = {
        "identity_contract": "exact-v2",
        "storage_gb": 256,
        "ram_gb": 8,
        "network": "5g",
        "sim_configuration": "dual_physical",
        "registration": "registered",
        "source_identity": {"adapter": "farnaa", "version": 1},
        "gtin": "4006381333931",
    }
    variant = ingest_record(source, raw)[0]
    from matching.exact_catalog import _source_proof, exact_identity_for

    assert exact_identity_for(variant).eligible
    assert _source_proof(variant) is None
    assert match_variant(variant).reason == "exact_source_evidence_missing"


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
