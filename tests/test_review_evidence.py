"""Evidence shown to operators must belong to the exact reviewed SKU revision."""

from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.template import Context, Template
from django.utils import timezone

from catalog.models import BaseProduct, Category, PageSnapshot, PriceObservation, Source, Store
from catalog.profiles import identity_key
from ingestion.services import ingest_record
from matching.evidence import evidence_snapshot_for_variant, source_evidence_context
from web.review_evidence import build_review_evidence

pytestmark = pytest.mark.django_db


@pytest.fixture
def source():
    Category.objects.get_or_create(slug="phone", defaults={"name": "موبایل"})
    store = Store.objects.create(slug="evidence", name="شاهد", website="https://shop.example")
    return Source.objects.create(
        store=store, key="evidence", base_url=store.website, adapter="inline"
    )


@pytest.fixture
def record():
    return {
        "external_id": "page-one",
        "url": "https://shop.example/product/one",
        "title": "Nova One 256GB",
        "category": "phone",
        "brand": "nova",
        "model": "one",
        "attributes": {"storage_gb": 256, "ram_gb": 8},
        "_parser_version": "evidence-fixture-1",
        "_retailer_evidence": {
            "field_evidence": {
                "storage_gb": {
                    "status": "observed",
                    "value": 256,
                    "observations": [
                        {
                            "source": "specifications[0]",
                            "label": "حافظه",
                            "raw": "256GB",
                            "normalized": 256,
                        }
                    ],
                },
                "package": {"status": "missing", "observations": []},
            }
        },
        "variants": [
            {
                "external_id": "sku-one",
                "price": None,
                "currency": "IRT",
                "price_kind": "unknown",
                "availability": "unknown",
                "condition": "unknown",
                "_price_evidence": {"raw": None, "source": "price"},
            }
        ],
    }


def fields(result):
    return {field["key"]: field for field in result["fields"]}


def test_missing_package_and_offer_terms_are_not_completed(source, record):
    variant = ingest_record(source, record)[0]
    result = build_review_evidence(variant)
    assert result["snapshot_status"] == "linked"
    assert result["snapshot"]["parser_version"] == "evidence-fixture-1"
    assert fields(result)["package"]["value"] is None
    assert fields(result)["package"]["status"] == "missing"
    assert fields(result)["storage_gb"]["status"] == "observed"
    assert fields(result)["storage_gb"]["observations"][0]["raw"] == "256GB"
    assert fields(result)["ram_gb"]["status"] == "recorded"
    assert result["missing"] == ["بسته محصول"]
    terms = {row["key"]: row["value"] for row in result["offers"][0]["terms"]}
    assert terms["price_toman"] == terms["condition"] == terms["price_kind"] == "نامشخص"
    assert terms["shipping_toman"] == terms["availability"] == "نامشخص"


def test_zero_shipping_remains_a_known_zero(source, record):
    record["variants"][0]["shipping"] = 0
    variant = ingest_record(source, record)[0]
    terms = build_review_evidence(variant)["offers"][0]["terms"]
    assert next(row["value"] for row in terms if row["key"] == "shipping_toman") == "0"


def test_snapshot_is_tied_to_reviewed_revision_not_latest_page(source, record):
    before = timezone.now() - timedelta(hours=2)
    first = ingest_record(source, record, observed_at=before)[0]
    old_snapshot = first.offers.get().observations.get().snapshot
    changed = deepcopy(record)
    changed["attributes"]["storage_gb"] = 512
    changed["_retailer_evidence"]["field_evidence"]["storage_gb"].update(value=512)
    second = ingest_record(source, changed, observed_at=before + timedelta(hours=1))[0]
    first.refresh_from_db()
    assert not first.is_current and second.revision == 2
    result = build_review_evidence(first)
    assert result["snapshot"]["id"] == old_snapshot.pk
    assert fields(result)["storage_gb"]["value"] == 256
    assert result["snapshot"]["id"] != build_review_evidence(second)["snapshot"]["id"]


def test_newer_page_snapshot_without_variant_observation_is_not_used(source, record):
    variant = ingest_record(source, record)[0]
    linked = evidence_snapshot_for_variant(variant)["snapshot"]
    unrelated = deepcopy(record)
    unrelated["_retailer_evidence"]["field_evidence"]["storage_gb"]["observations"][0]["raw"] = (
        "unlinked claim"
    )
    PageSnapshot.objects.create(
        page=variant.page,
        content_hash="new-unlinked-snapshot",
        raw_data=unrelated,
        parser_version="another-version",
    )
    result = build_review_evidence(variant)
    assert result["snapshot"]["id"] == linked.pk
    assert fields(result)["storage_gb"]["observations"][0]["raw"] == "256GB"


def test_content_capture_time_and_repeated_observation_time_stay_distinct(source, record):
    before = timezone.now() - timedelta(hours=2)
    variant = ingest_record(source, record, observed_at=before)[0]
    later = before + timedelta(hours=1)
    ingest_record(source, record, observed_at=later)
    result = build_review_evidence(variant)
    assert PageSnapshot.objects.count() == 1
    assert result["snapshot"]["fetched_at"] == before
    assert result["snapshot"]["observed_at"] == later


@pytest.mark.parametrize("corruption", ["sku", "identity", "category", "page", "duplicate"])
def test_mismatched_link_does_not_become_revision_evidence(source, record, corruption):
    variant = ingest_record(source, record)[0]
    original = evidence_snapshot_for_variant(variant)["snapshot"]
    raw = deepcopy(record)
    page = variant.page
    if corruption == "sku":
        raw["variants"][0]["external_id"] = "other-sku"
    elif corruption == "identity":
        raw["attributes"]["storage_gb"] = 64
    elif corruption == "category":
        raw["category"] = "tablet"
    elif corruption == "duplicate":
        raw["variants"].append(deepcopy(raw["variants"][0]))
    else:
        other = deepcopy(record)
        other["external_id"] = "other-page"
        page = ingest_record(source, other)[0].page
    snapshot = PageSnapshot.objects.create(
        page=page, content_hash="mismatch-link", raw_data=raw, parser_version="mismatch"
    )
    PriceObservation.objects.create(
        offer=variant.offers.get(),
        snapshot=snapshot,
        availability="unknown",
        event_key="mismatch-observation",
        observed_at=timezone.now() + timedelta(seconds=1),
    )
    result = build_review_evidence(variant)
    assert result["snapshot"]["id"] == original.pk
    assert result["warning"]
    assert fields(result)["storage_gb"]["value"] == 256


def test_missing_observation_never_falls_back_to_page_snapshot(source, record):
    variant = ingest_record(source, record)[0]
    # A different SKU is deliberately created without an observation history.
    variant.pk = None
    variant.external_id = "unobserved-sku"
    variant.save(force_insert=True)
    result = build_review_evidence(variant)
    assert result["snapshot"] is None and result["snapshot_status"] == "missing"
    assert fields(result)["storage_gb"]["status"] == "unverified"
    assert fields(result)["storage_gb"]["observations"] == []


def test_conflicting_claims_are_shown_without_accepting_either_value(source, record):
    record["attributes"].pop("ram_gb")
    record["attributes"]["identity_conflicts"] = ["ram_gb"]
    record["_retailer_evidence"]["field_evidence"]["ram_gb"] = {
        "status": "conflict",
        "observations": [
            {"source": "title", "raw": "RAM 8GB", "normalized": 8},
            {"source": "spec", "raw": "RAM 6GB", "normalized": 6},
        ],
    }
    variant = ingest_record(source, record)[0]
    result = build_review_evidence(variant)
    ram = fields(result)["ram_gb"]
    assert ram["value"] is None and ram["status"] == "conflict"
    assert [row["raw"] for row in ram["observations"]] == ["RAM 8GB", "RAM 6GB"]
    assert "رم (گیگابایت)" in result["conflicts"]


def test_page_level_field_claim_does_not_prove_an_overriding_sku_value(source, record):
    record["variants"][0]["attributes"] = {"storage_gb": 512}
    variant = ingest_record(source, record)[0]
    result = build_review_evidence(variant)
    assert fields(result)["storage_gb"]["value"] == 512
    assert fields(result)["storage_gb"]["status"] == "conflict"


def test_candidate_unknown_is_not_equal_and_capacity_difference_is_conflict(source, record):
    variant = ingest_record(source, record)[0]
    attrs = {"storage_gb": 512, "ram_gb": 8}
    product = BaseProduct.objects.create(
        category=variant.category,
        title="Nova One 512GB",
        brand=variant.brand,
        model=variant.model,
        attributes=attrs,
        identity_key=identity_key("phone", variant.brand, variant.model, attrs),
    )
    comparison = build_review_evidence(variant, [product])["candidates"][0]
    rows = {row["key"]: row for row in comparison["rows"]}
    assert comparison["has_conflicts"]
    assert rows["storage_gb"]["status"] == "conflict"
    assert rows["storage_gb"]["source_value"] == "256"
    assert rows["storage_gb"]["candidate_value"] == "512"
    assert rows["package"]["status"] == "unknown"
    assert rows["ram_gb"]["status"] == "equal"


@pytest.mark.parametrize(
    "url", ["javascript:alert(1)", "https://evil.example/", "//shop.example/x"]
)
def test_source_link_rejects_unsafe_or_unrelated_origins(source, record, url):
    variant = ingest_record(source, record)[0]
    variant.page.url = url
    result = build_review_evidence(variant)
    assert result["source_url"] == ""
    assert result["snapshot"]["source_url"] == record["url"]


def test_raw_evidence_remains_plain_text_and_django_autoescapes(source, record):
    attack = '<img src=x onerror="alert(1)">'
    record["_retailer_evidence"]["field_evidence"]["storage_gb"]["observations"][0]["raw"] = attack
    variant = ingest_record(source, record)[0]
    result = build_review_evidence(variant)
    raw = fields(result)["storage_gb"]["observations"][0]["raw"]
    assert raw == attack
    html = Template("{{ raw }}").render(Context({"raw": raw}))
    assert "<img" not in html and "&lt;img" in html


def test_generic_phone_child_evidence_remains_specific_to_child(source, record):
    record.pop("_retailer_evidence")
    record["variants"][0]["_phone_identity_evidence"] = {
        "schema_model": "One",
        "title_model": "One",
        "title_attributes": {"storage_gb": 256},
        "package": {"status": "missing", "observations": []},
    }
    variant = ingest_record(source, record)[0]
    result = build_review_evidence(variant)
    assert fields(result)["storage_gb"]["status"] == "observed"
    assert fields(result)["model"]["observations"] == [
        {"source": "schema.model", "label": "", "raw": "One", "normalized": ""},
        {"source": "title.model", "label": "", "raw": "One", "normalized": ""},
    ]
    assert fields(result)["package"]["value"] is None


def test_display_and_token_use_the_same_observation_even_if_newer_evidence_arrives(source, record):
    before = timezone.now() - timedelta(hours=2)
    variant = ingest_record(source, record, observed_at=before)[0]
    shown_link = evidence_snapshot_for_variant(variant)
    changed = deepcopy(record)
    changed["variants"][0]["price"] = 100
    changed["variants"][0]["price_kind"] = "cash"
    ingest_record(source, changed, observed_at=before + timedelta(hours=1))
    current_link = evidence_snapshot_for_variant(variant)
    assert current_link["snapshot"].pk != shown_link["snapshot"].pk
    with (
        patch(
            "web.review_evidence.evidence_snapshot_for_variant", return_value=shown_link
        ) as lookup,
        patch(
            "matching.evidence.evidence_snapshot_for_variant",
            side_effect=AssertionError("Must not read a newer undisplayed snapshot for the token"),
        ),
    ):
        result = build_review_evidence(variant)
    lookup.assert_called_once_with(variant)
    context = result["token_source"]
    assert context["snapshot_id"] == result["snapshot"]["id"] == shown_link["snapshot"].pk
    assert context["observation_id"] == result["snapshot"]["observation_id"]
    assert context["fetched_at"] == result["snapshot"]["fetched_at"].isoformat()
    assert context["observed_at"] == result["snapshot"]["observed_at"].isoformat()
    assert context != source_evidence_context(variant)


def test_missing_evidence_token_contains_no_fabricated_snapshot(source, record):
    variant = ingest_record(source, record)[0]
    variant.pk = None
    variant.external_id = "no-history"
    variant.save(force_insert=True)
    result = build_review_evidence(variant)
    assert result["token_source"] == {
        "status": "missing",
        "variant_id": variant.pk,
        "revision": variant.revision,
        "identity_hash": variant.identity_hash,
        "page_id": variant.page_id,
        "source_url": variant.page.url,
        "snapshot_id": None,
        "content_hash": None,
        "parser_version": None,
        "fetched_at": None,
        "observation_id": None,
        "observed_at": None,
    }


def test_valid_evidence_is_found_after_more_than_one_hundred_mismatched_links(source, record):
    before = timezone.now() - timedelta(hours=2)
    variant = ingest_record(source, record, observed_at=before)[0]
    original = evidence_snapshot_for_variant(variant)["snapshot"]
    raw = deepcopy(record)
    raw["variants"][0]["external_id"] = "unrelated-sku"
    mismatch = PageSnapshot.objects.create(
        page=variant.page, content_hash="long-history-mismatch", raw_data=raw
    )
    offer = variant.offers.get()
    PriceObservation.objects.bulk_create(
        [
            PriceObservation(
                offer=offer,
                snapshot=mismatch,
                availability="unknown",
                observed_at=before + timedelta(seconds=index + 1),
                event_key=f"mismatched-link-{index}",
            )
            for index in range(105)
        ]
    )
    linked = evidence_snapshot_for_variant(variant)
    assert linked["snapshot"].pk == original.pk
    assert linked["status"] == "linked" and linked["skipped_count"] == 105


def test_stored_hash_cannot_link_evidence_to_changed_live_identity(source, record):
    variant = ingest_record(source, record)[0]
    original_hash = variant.identity_hash
    variant.attributes = {**variant.attributes, "ram_gb": 16}
    variant.save(update_fields=["attributes"])
    variant.refresh_from_db()
    assert variant.identity_hash == original_hash
    result = build_review_evidence(variant)
    assert result["snapshot_status"] == "mismatch" and result["snapshot"] is None
    assert result["token_source"]["snapshot_id"] is None
    assert fields(result)["ram_gb"]["value"] == 16
    assert fields(result)["ram_gb"]["status"] == "unverified"
    assert not fields(result)["ram_gb"]["observations"]


def test_comparison_uses_the_matching_normalization_for_brand_alias_and_model_case(source, record):
    record["brand"] = "Samsung"
    variant = ingest_record(source, record)[0]
    variant.brand = "سامسونگ"
    variant.model = "ONE"
    variant.save(update_fields=["brand", "model"])
    product = BaseProduct.objects.create(
        category=variant.category,
        title="Samsung One 256GB",
        brand="samsung",
        model="one",
        attributes=variant.attributes,
        identity_key=variant.identity_hash,
    )
    result = build_review_evidence(variant, [product])
    assert result["snapshot_status"] == "linked"
    comparison = result["candidates"][0]
    rows = {row["key"]: row for row in comparison["rows"]}
    assert rows["brand"]["source_value"] == "سامسونگ"
    assert rows["model"]["source_value"] == "ONE"
    assert rows["brand"]["status"] == rows["model"]["status"] == "equal"
    assert not comparison["has_conflicts"]
