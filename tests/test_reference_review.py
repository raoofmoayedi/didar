"""Reference packets describe all real evidence without creating decisions or facts."""

import json
from copy import deepcopy
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from catalog.models import CatalogProduct, Category, Offer, Source, Store
from catalog.profiles import identity_key
from ingestion.services import ingest_record
from matching.reference import build_reference_report

pytestmark = pytest.mark.django_db


@pytest.fixture
def source_factory():
    Category.objects.get_or_create(slug="phone", defaults={"name": "Phone"})

    def make(key, host=None, **kwargs):
        store = Store.objects.create(
            slug=key, name=key, website=f"https://{host or key + '.example'}"
        )
        return Source.objects.create(
            store=store, key=key, base_url=store.website, adapter="inline", **kwargs
        )

    return make


@pytest.fixture
def record():
    fields = {
        "brand": "nova",
        "model": "one",
        "storage_gb": 256,
        "ram_gb": 8,
        "network": "5g",
        "package": "standard",
    }
    return {
        "external_id": "one",
        "url": "https://first.example/products/one",
        "category": "phone",
        "title": "Nova One 256GB",
        "brand": "nova",
        "model": "one",
        "attributes": {
            key: value for key, value in fields.items() if key not in {"brand", "model"}
        },
        "_retailer_evidence": {
            "field_evidence": {
                key: {
                    "status": "observed",
                    "value": value,
                    "observations": [
                        {"source": f"explicit.{key}", "raw": value, "normalized": value}
                    ],
                }
                for key, value in fields.items()
            }
        },
        "variants": [
            {
                "external_id": "sku-one",
                "price": 1000000,
                "currency": "IRT",
                "price_kind": "cash",
                "condition": "new",
                "availability": "in_stock",
                "registration": "registered",
                "_condition_evidence": {
                    "status": "observed",
                    "observations": [
                        {
                            "source": "jsonld.itemCondition",
                            "raw": "https://schema.org/NewCondition",
                            "value": "new",
                        }
                    ],
                },
                "_stock_evidence": {"source": "seller_items.available", "raw": 2},
                "_price_evidence": {
                    "source": "seller_items",
                    "policy": "regular_toman_price_excludes_loan_bnpl",
                    "raw_price": 1000000,
                },
                "_registration_evidence": {
                    "status": "observed",
                    "observations": [
                        {"source": "offer.registration", "raw": "registered", "value": "registered"}
                    ],
                },
            }
        ],
    }


def ingest(source, record):
    record = deepcopy(record)
    record["url"] = source.base_url + "/products/" + record["external_id"]
    return ingest_record(source, record)


def plan(*variants, kind="candidate"):
    return {
        "schema_version": 1,
        "label": "Explicit test scope",
        "cases": [
            {
                "id": "one",
                "kind": kind,
                "page_ids": list(dict.fromkeys(v.page_id for v in variants)),
                "reason": "A selected cross-site pair for evidence review.",
            }
        ],
    }


def test_complete_packet_is_json_read_only_and_never_human_approved(source_factory, record):
    left = ingest(source_factory("first"), record)[0]
    right = ingest(source_factory("second"), record)[0]
    with CaptureQueriesContext(connection) as queries:
        report = build_reference_report(plan(left, right))
    assert all(
        not row["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))
        for row in queries
    )
    assert json.loads(json.dumps(report)) == report
    assert report["counts"]["approved_count"] == 0
    assert report["counts"]["ready_for_human_review"] == 1
    assert report["cases"][0]["assessment"] == "ready_for_human_review"
    assert not report["cases"][0]["human_approved"]
    assert report["counts"]["evidence_complete_offers"] == 2


def test_missing_ram_network_and_package_are_required_not_completed(source_factory, record):
    for key in ("ram_gb", "network", "package"):
        record["attributes"].pop(key)
        record["_retailer_evidence"]["field_evidence"].pop(key)
    variant = ingest(source_factory("first"), record)[0]
    report = build_reference_report(plan(variant))
    fields = {field["key"]: field for field in report["cases"][0]["variants"][0]["fields"]}
    for key in ("ram_gb", "network", "package"):
        assert fields[key]["required_for_reference"] and fields[key]["value"] is None
        assert fields[key]["status"] == "missing"
    assert report["counts"]["approved_count"] == report["counts"]["ready_for_human_review"] == 0


def test_status_flag_and_value_without_observation_are_not_proof(source_factory, record):
    record["_retailer_evidence"]["field_evidence"]["package"]["observations"] = []
    variant = ingest(source_factory("first"), record)[0]
    data = build_reference_report(plan(variant))["cases"][0]["variants"][0]
    package = next(field for field in data["fields"] if field["key"] == "package")
    assert package["value"] == "standard" and package["status"] == "recorded"
    assert data["legacy_package_status"] == "recorded_package_without_source_proof"


def test_recorded_values_are_not_observed_evidence(source_factory, record):
    record.pop("_retailer_evidence")
    variant = ingest(source_factory("first"), record)[0]
    data = build_reference_report(plan(variant))["cases"][0]["variants"][0]
    assert {field["status"] for field in data["fields"] if field["required_for_reference"]} == {
        "recorded"
    }
    assert all(field["observations"] for field in data["fields"] if field["required_for_reference"])


@pytest.mark.parametrize(
    "hosts", [("shop.example", "shop.example"), ("www.shop.example", "shop.example")]
)
def test_two_sources_on_same_hostname_do_not_establish_two_sites(source_factory, record, hosts):
    left = ingest(source_factory("first", hosts[0]), record)[0]
    right = ingest(source_factory("second", hosts[1]), record)[0]
    case = build_reference_report(plan(left, right))["cases"][0]
    assert not case["distinct_sites_and_stores"] and case["independent_site_count"] == 1
    assert case["assessment"] == "insufficient_evidence"


def test_same_store_on_two_hostnames_is_not_independent(source_factory, record):
    first = source_factory("first")
    second = Source.objects.create(
        store=first.store, key="another", base_url="https://another.example"
    )
    left, right = ingest(first, record)[0], ingest(second, record)[0]
    case = build_reference_report(plan(left, right))["cases"][0]
    assert len(case["hostnames"]) == 2 and not case["distinct_sites_and_stores"]


def test_every_current_variant_is_included_and_a_bad_sibling_blocks_readiness(
    source_factory, record
):
    extra = deepcopy(record["variants"][0])
    extra["external_id"] = "unknown-package-sibling"
    extra["attributes"] = {"package": "unknown"}
    record["variants"].append(extra)
    left = ingest(source_factory("first"), record)
    right = ingest(source_factory("second"), record)
    report = build_reference_report(plan(left[0], right[0]))
    assert report["counts"]["variants"] == 4 and report["counts"]["offers"] == 4
    case = report["cases"][0]
    assert len(case["pairs"]) == 4 and case["assessment"] == "insufficient_evidence"
    assert {v["id"] for v in case["variants"]} == {v.pk for v in left + right}


def test_pair_capacity_conflict_is_recorded_without_label(source_factory, record):
    left = ingest(source_factory("first"), record)[0]
    record["attributes"]["storage_gb"] = 512
    record["_retailer_evidence"]["field_evidence"]["storage_gb"].update(
        value=512, observations=[{"source": "spec.storage", "raw": "512GB", "normalized": 512}]
    )
    right = ingest(source_factory("second"), record)[0]
    case = build_reference_report(plan(left, right, kind="conflict_control"))["cases"][0]
    assert case["assessment"] == "hard_conflict"
    assert case["pairs"][0]["hard_conflicts"] == ["storage_gb"]
    assert not case["human_approved"]


def test_source_internal_conflict_is_retained(source_factory, record):
    record["attributes"].pop("ram_gb")
    record["attributes"]["identity_conflicts"] = ["ram_gb"]
    record["_retailer_evidence"]["field_evidence"]["ram_gb"] = {
        "status": "conflict",
        "observations": [
            {"source": "spec", "raw": "8GB", "normalized": 8},
            {"source": "title", "raw": "6GB", "normalized": 6},
        ],
    }
    variant = ingest(source_factory("first"), record)[0]
    case = build_reference_report(plan(variant, kind="conflict_control"))["cases"][0]
    data = case["variants"][0]
    field = next(field for field in data["fields"] if field["key"] == "ram_gb")
    assert field["value"] is None and field["status"] == "conflict"
    assert "identity:ram_gb:conflict" in data["blockers"]
    assert case["assessment"] == "hard_conflict"
    assert case["source_identity_conflicts"] == [{"variant_id": variant.pk, "fields": ["ram_gb"]}]


def test_observation_of_another_seller_never_proves_this_offer(source_factory, record):
    variant = ingest(source_factory("first"), record)[0]
    other = source_factory("second")
    Offer.objects.create(
        variant=variant, seller=other.store, price_toman=1000000, registration="registered"
    )
    offers = build_reference_report(plan(variant))["cases"][0]["variants"][0]["offers"]
    assert len(offers) == 2 and offers[0]["evidence_complete"]
    assert offers[1]["snapshot"] is None and offers[1]["raw_claims"] == {}
    assert "missing_exact_offer_evidence" in offers[1]["blockers"]


def test_numeric_price_without_payment_mode_proof_does_not_become_cash(source_factory, record):
    item = record["variants"][0]
    item["price_kind"] = "unknown"
    item["_price_evidence"] = {
        "source": "variants.SellerPrice",
        "raw": 1000000,
        "status": "payment_mode_unverified",
    }
    variant = ingest(source_factory("first"), record)[0]
    offer = build_reference_report(plan(variant))["cases"][0]["variants"][0]["offers"][0]
    assert offer["terms"]["price_toman"] == 1000000 and offer["terms"]["price_kind"] == "unknown"
    assert offer["raw_numeric_toman"] == 1000000
    assert offer["evidence_status"]["price_kind"] == "unverified"
    assert not offer["stored_terms_eligible"] and not offer["evidence_complete"]


def test_stale_stored_hash_cannot_supply_snapshot_or_raw_offer_claims(source_factory, record):
    variant = ingest(source_factory("first"), record)[0]
    variant.attributes = {**variant.attributes, "ram_gb": 16}
    variant.save(update_fields=["attributes"])
    data = build_reference_report(plan(variant))["cases"][0]["variants"][0]
    assert data["snapshot"]["status"] == "mismatch" and data["snapshot"]["snapshot_id"] is None
    assert data["offers"][0]["raw_claims"] == {}
    assert data["offers"][0]["observation_id"] is None


def test_registration_default_meets_stored_filter_but_never_certifies_offer(source_factory, record):
    record["variants"][0].pop("_registration_evidence")
    source = source_factory("first", config={"defaults": {"registration": "registered"}})
    variant = ingest(source, record)[0]
    offer = build_reference_report(plan(variant))["cases"][0]["variants"][0]["offers"][0]
    assert offer["stored_terms_eligible"] and not offer["evidence_complete"]
    assert offer["evidence_status"]["registration"] == "source_default_unverified"
    assert "registration_evidence:source_default_unverified" in offer["blockers"]


def test_old_canonical_package_is_explicitly_unreconciled(source_factory, record):
    attrs = deepcopy(record["attributes"])
    record["attributes"].pop("package")
    record["_retailer_evidence"]["field_evidence"].pop("package")
    variant = ingest(source_factory("first"), record)[0]
    variant.product = CatalogProduct.objects.create(
        category=variant.category,
        title="Old canonical",
        brand=variant.brand,
        model=variant.model,
        attributes=attrs,
        identity_key=identity_key("phone", variant.brand, variant.model, attrs),
    )
    variant.save(update_fields=["product"])
    data = build_reference_report(plan(variant))["cases"][0]["variants"][0]
    assert data["canonical_package"] == "standard"
    assert data["legacy_package_status"] == "canonical_package_without_current_source_proof"
    assert "unreconciled_legacy_package" in data["blockers"]


def test_changed_current_offer_does_not_inherit_older_proof(source_factory, record):
    variant = ingest(source_factory("first"), record)[0]
    variant.offers.update(price_toman=2000000)
    offer = build_reference_report(plan(variant))["cases"][0]["variants"][0]["offers"][0]
    assert not offer["current_matches_observation"] and not offer["evidence_complete"]
    assert "current_offer_differs_from_observation" in offer["blockers"]


def test_future_and_stale_prices_do_not_meet_stored_filters(source_factory, record):
    variant = ingest(source_factory("first"), record)[0]
    now = timezone.now()
    variant.offers.update(last_seen_at=now - timedelta(days=999))
    report = build_reference_report(plan(variant), now=now)
    assert "stale_price" in report["cases"][0]["variants"][0]["offers"][0]["stored_terms_blockers"]
    variant.offers.update(last_seen_at=now + timedelta(days=1))
    report = build_reference_report(plan(variant), now=now)
    assert "future_price" in report["cases"][0]["variants"][0]["offers"][0]["stored_terms_blockers"]


@pytest.mark.parametrize(
    "mutation",
    [
        lambda p: p.update(schema_version=True),
        lambda p: p.update(extra="ignored"),
        lambda p: p.update(cases=[]),
        lambda p: p["cases"].append(deepcopy(p["cases"][0])),
        lambda p: p["cases"][0].update(page_ids=[True]),
        lambda p: p["cases"][0].update(page_ids=[0]),
        lambda p: p["cases"][0].update(page_ids=[1, 1]),
        lambda p: p["cases"][0].update(kind=[]),
        lambda p: p["cases"][0].update(reason=""),
    ],
)
def test_invalid_plan_fails_instead_of_silently_changing_scope(source_factory, record, mutation):
    variant = ingest(source_factory("first"), record)[0]
    data = plan(variant)
    mutation(data)
    with pytest.raises(ValueError):
        build_reference_report(data)


@pytest.mark.parametrize(
    "invalid", ["missing", "disabled", "inactive", "demo", "nonphone", "no_current"]
)
def test_unusable_page_fails_instead_of_being_excluded(source_factory, record, invalid):
    source = source_factory("first")
    variant = ingest(source, record)[0]
    data = plan(variant)
    if invalid == "missing":
        data["cases"][0]["page_ids"] = [999999]
    elif invalid == "disabled":
        source.enabled = False
        source.save(update_fields=["enabled"])
    elif invalid in {"inactive", "demo"}:
        setattr(
            source.store, "is_active" if invalid == "inactive" else "is_demo", invalid != "inactive"
        )
        source.store.save()
    elif invalid == "nonphone":
        variant.category = Category.objects.create(slug="tablet", name="Tablet")
        variant.save(update_fields=["category"])
    else:
        variant.is_current = False
        variant.save(update_fields=["is_current"])
    with pytest.raises(ValueError):
        build_reference_report(data)
