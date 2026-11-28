"""Semantic label suggestions stay scoped to selected merchant evidence."""

import json
from copy import deepcopy
from unittest.mock import Mock

import pytest

from catalog.models import AIResult, BaseProduct, Category, Source, SourceVariant, Store
from ingestion.approved_identity_mapping import normalize_source_label
from ingestion.services import ingest_record
from matching.llm import AdjudicationUnavailable, suggest_identity_label_mappings
from matching.llm_evidence import extraction_payload
from matching.llm_label_mapping import label_mapping_payload, validate_mappings
from matching.services import match_variant

pytestmark = pytest.mark.django_db

LABEL = "Handset provisioning authorization"


def property_row(label, value, *, mapped=None):
    return {
        "label": label if mapped is None else mapped,
        "raw_label": label,
        "value": value,
        "source": "fixture.selected_property",
    }


@pytest.fixture
def source():
    Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(
        slug="mapping-shop", name="Mapping shop", website="https://shop.example"
    )
    return Source.objects.create(
        store=store, key="mapping-source", base_url=store.website, adapter="jsonld"
    )


@pytest.fixture
def record():
    return {
        "external_id": "one",
        "url": "https://shop.example/product/one",
        "title": "Nova One",
        "category": "phone",
        "brand": "nova",
        "model": "one",
        "attributes": {
            "storage_gb": 128,
            "ram_gb": 6,
            "network": "4g",
            "package": "standard",
            "sim_configuration": "dual_physical",
        },
        "variants": [
            {
                "external_id": "sku-one",
                "price": 10,
                "currency": "IRT",
                "_selected_properties": [property_row(LABEL, "registered")],
            }
        ],
    }


@pytest.fixture
def free_configuration(settings):
    settings.LLM_API_KEY = "test-only"
    settings.LLM_BASE_URL = "https://openrouter.ai/api/v1"
    settings.LLM_MODEL = "google/gemma-4-31b-it:free"
    settings.LLM_RESPONSE_FORMAT = "json_object"
    return settings


def mock_response(result, status=200):
    body = {"choices": [{"message": {"content": json.dumps(result)}}], "usage": {"total_tokens": 8}}
    mocked = Mock(status_code=status)
    mocked.iter_content.return_value = [json.dumps(body).encode()]
    return mocked


def test_semantic_mapping_is_cached_review_only(source, record, free_configuration, monkeypatch):
    variant = ingest_record(source, record)[0]
    before = deepcopy(variant.attributes)
    payload, permitted, context = label_mapping_payload(variant, ["registration"])
    assert payload["unknown_properties"] == [
        {
            "label": LABEL,
            "source_path": "/variants/0/_selected_properties/0/value",
            "quote": "registered",
            "compatible_fields": [{"field": "registration", "value": "registered"}],
        }
    ]
    proposal = next(iter(permitted.values()))
    post = Mock(return_value=mock_response({"mappings": [proposal]}))
    monkeypatch.setattr("matching.llm.requests.post", post)

    result, key = suggest_identity_label_mappings(variant, ["registration"])
    assert result == {"mappings": [proposal], "source": context}
    assert result["source"]["revision"] == variant.revision
    assert result["source"]["content_hash"]
    assert suggest_identity_label_mappings(variant, ["registration"]) == (result, key)
    assert post.call_count == 1
    request = post.call_args.kwargs["json"]
    assert request["model"].endswith(":free")
    assert request["provider"]["max_price"] == {
        "prompt": 0,
        "completion": 0,
        "request": 0,
        "image": 0,
    }
    assert "label meaning" in request["messages"][0]["content"]
    assert AIResult.objects.get(cache_key=key).result == {"mappings": [proposal]}
    variant.refresh_from_db()
    assert variant.attributes == before
    assert variant.product_id is None
    assert not BaseProduct.objects.exists()


@pytest.mark.parametrize(
    "changed",
    [
        {"field": "package"},
        {"quote": "unregistered"},
        {"label": "Another label"},
        {"source_path": "/variants/1/_selected_properties/0/value"},
        {"value": "unregistered"},
        {"value": True},
        {"extra": "fabricated"},
    ],
)
def test_mapping_rejects_hallucinated_evidence(source, record, changed):
    variant = ingest_record(source, record)[0]
    _, permitted, _ = label_mapping_payload(variant, ["registration"])
    proposal = {**next(iter(permitted.values())), **changed}
    with pytest.raises(ValueError):
        validate_mappings({"mappings": [proposal]}, permitted, variant)


def test_mapping_only_reads_selected_variant_and_excludes_existing_labels(source, record):
    record["_selected_properties"] = [property_row("parent label", "registered")]
    record["variants"][0]["_selected_properties"].extend(
        [
            property_row("وضعیت رجیستری", "registered"),
            property_row("already mapped", "registered", mapped="registration"),
        ]
    )
    record["variants"].append(
        {
            "external_id": "sku-two",
            "price": 20,
            "currency": "IRT",
            "_selected_properties": [property_row("sibling label", "unregistered")],
        }
    )
    variant = ingest_record(source, record)[0]
    payload, permitted, _ = label_mapping_payload(variant, ["registration"])
    assert [row["label"] for row in payload["unknown_properties"]] == [LABEL]
    assert {item["label"] for item in permitted.values()} == {LABEL}


def test_approved_label_or_conflicting_value_or_no_unit_skips_model(source, record, monkeypatch):
    variant = ingest_record(source, record)[0]
    source.config = {
        "identity_label_map": {"phone": {normalize_source_label(LABEL): {"field": "registration"}}}
    }
    source.save(update_fields=["config"])
    variant = SourceVariant.objects.get(pk=variant.pk)
    post = Mock(side_effect=AssertionError("No provider call is authorized without candidates"))
    monkeypatch.setattr("matching.llm.requests.post", post)
    assert suggest_identity_label_mappings(variant, ["registration"])[0]["mappings"] == []
    source.config = {}
    source.save(update_fields=["config"])

    record["external_id"] = "two"
    record["url"] = "https://shop.example/product/two"
    record["attributes"].pop("ram_gb")
    record["variants"][0]["_selected_properties"] = [
        property_row(LABEL, "registered"),
        property_row(LABEL, "unregistered"),
        property_row("Factory memory tier", "8"),
    ]
    variant = ingest_record(source, record)[0]
    assert suggest_identity_label_mappings(variant, ["registration", "ram_gb"])[0]["mappings"] == []
    assert not post.called


def test_matching_saves_mapping_suggestion_in_review(
    source, record, free_configuration, monkeypatch
):
    variant = ingest_record(source, record)[0]
    _, permitted, _ = label_mapping_payload(variant, ["registration"])
    _, full_evidence, _ = extraction_payload(variant, include_existing=True)
    post = Mock(
        side_effect=[
            mock_response({"claims": list(full_evidence.values())}),
            mock_response({"mappings": list(permitted.values())}),
        ]
    )
    monkeypatch.setattr("matching.llm.requests.post", post)
    review = match_variant(variant)
    assert review.reason == "exact_identity_incomplete"
    evidence = review.evidence["llm_label_mappings"]
    assert evidence["mappings"] == list(permitted.values())
    assert evidence["source"]["variant_id"] == variant.pk
    assert post.call_count == 2
    assert review.evidence["llm_extraction_status"] == "llm_complete"
    assert not BaseProduct.objects.exists()
    variant.refresh_from_db()
    assert "registration" not in variant.attributes


def test_mapping_refuses_paid_provider_and_rate_limit_is_review_only(
    source, record, free_configuration, monkeypatch
):
    variant = ingest_record(source, record)[0]
    _, full_evidence, _ = extraction_payload(variant, include_existing=True)
    post = Mock(
        side_effect=[
            mock_response({"claims": list(full_evidence.values())}),
            mock_response({}, status=429),
        ]
    )
    monkeypatch.setattr("matching.llm.requests.post", post)
    free_configuration.LLM_BASE_URL = "https://api.openai.com/v1"
    with pytest.raises(AdjudicationUnavailable, match="llm_free_provider_required"):
        suggest_identity_label_mappings(variant, ["registration"])
    assert not post.called
    free_configuration.LLM_BASE_URL = "https://openrouter.ai/api/v1"
    review = match_variant(variant)
    assert review.reason == "exact_identity_incomplete"
    assert review.evidence["llm_label_mapping_status"] == "llm_rate_limited"
    assert review.evidence["llm_status"] == "llm_rate_limited"
    assert post.call_count == 2
