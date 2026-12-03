"""LLM identity suggestions require an exact source observation and a free route."""

import json
from copy import deepcopy
from datetime import timedelta
from unittest.mock import Mock

import pytest
from django.utils import timezone

from catalog.models import AIResult, CatalogProduct, Category, Source, Store
from ingestion.identity_evidence import selected_claim
from ingestion.services import ingest_record
from matching.llm import (
    PROMPT_VERSION,
    AdjudicationUnavailable,
    adjudicate,
    extract_identity_evidence,
)
from matching.llm_evidence import extraction_payload, validate_claims

pytestmark = pytest.mark.django_db


@pytest.fixture
def source():
    Category.objects.get_or_create(slug="phone", defaults={"name": "Phone"})
    store = Store.objects.create(
        slug="llm-evidence", name="Evidence", website="https://shop.example"
    )
    return Source.objects.create(
        store=store, key="llm-evidence", base_url=store.website, adapter="inline"
    )


@pytest.fixture
def record():
    return {
        "external_id": "phone-page",
        "url": "https://shop.example/product/phone",
        "title": "Nova One",
        "category": "phone",
        "brand": "nova",
        "model": "one",
        "attributes": {"حافظه داخلی": "۲۵۶ گیگابایت", "نوع بسته بندی": "استاندارد"},
        "variants": [{"external_id": "sku-one", "price": 10, "currency": "IRT"}],
    }


@pytest.fixture
def free_configuration(settings):
    settings.LLM_API_KEY = "test-only"
    settings.LLM_BASE_URL = "https://openrouter.ai/api/v1"
    settings.LLM_MODEL = "google/gemma-4-31b-it:free"
    settings.LLM_RESPONSE_FORMAT = "json_object"
    return settings


def response(result, status=200):
    body = {"choices": [{"message": {"content": json.dumps(result)}}], "usage": {"total_tokens": 8}}
    mocked = Mock(status_code=status)
    mocked.iter_content.return_value = [json.dumps(body).encode()]
    return mocked


def test_full_audit_includes_existing_selected_claims_without_mutating_catalog(
    source, record, free_configuration, monkeypatch
):
    record["attributes"] = {}
    record["variants"][0].update(
        _selected_entity={"brand": "Nova", "model": "One", "source": "fixture.selected"},
        _selected_identity=[
            selected_claim("storage_gb", "۲۵۶ گیگابایت", "fixture.storage"),
            selected_claim("package", "standard", "fixture.package"),
            selected_claim("registration", "registered", "fixture.registration"),
        ],
    )
    variant = ingest_record(source, record)[0]
    before = deepcopy(variant.attributes)
    _, default_claims, _ = extraction_payload(variant)
    assert not default_claims
    payload, permitted, _ = extraction_payload(variant, include_existing=True)
    assert payload["include_existing"] is True
    assert {claim["field"]: claim["value"] for claim in permitted.values()} == {
        "brand": "nova",
        "model": "one",
        "storage_gb": 256,
        "package": "standard",
        "registration": "registered",
    }
    assert all(claim["source_path"].startswith("/variants/0/") for claim in permitted.values())
    claims = list(permitted.values())
    post = Mock(return_value=response({"claims": claims}))
    monkeypatch.setattr("matching.llm.requests.post", post)
    proposal, key = extract_identity_evidence(variant, include_existing=True)
    assert proposal["fields"]["storage_gb"] == 256
    assert key is not None
    assert post.called
    variant.refresh_from_db()
    assert variant.attributes == before
    assert not CatalogProduct.objects.exists()


def test_full_audit_does_not_offer_a_contradiction_of_stored_identity(source, record):
    record["attributes"] = {"storage_gb": 256, "package": "standard"}
    record["variants"][0]["_selected_properties"] = [
        {"label": "storage_gb", "value": "128 GB", "source": "fixture.other_capacity"}
    ]
    variant = ingest_record(source, record)[0]
    _, permitted, _ = extraction_payload(variant, ["storage_gb"], include_existing=True)
    assert not permitted


def test_verified_claims_are_cached_proposals_without_mutating_catalog(
    source, record, free_configuration, monkeypatch
):
    variant = ingest_record(source, record)[0]
    before = deepcopy(variant.attributes)
    _, permitted, context = extraction_payload(variant)
    claims = list(permitted.values())
    assert {claim["field"]: claim["value"] for claim in claims} == {
        "storage_gb": 256,
        "package": "standard",
    }
    assert context["status"] == "linked"
    assert all(claim["source_path"].startswith("/attributes/") for claim in claims)
    post = Mock(return_value=response({"claims": claims}))
    monkeypatch.setattr("matching.llm.requests.post", post)

    proposal, key = extract_identity_evidence(variant)
    assert proposal["fields"] == {"storage_gb": 256, "package": "standard"}
    assert proposal["source"]["content_hash"] == context["content_hash"]
    assert proposal["source"]["revision"] == variant.revision
    assert proposal["evidence"]["storage_gb"]["quote"] == "۲۵۶ گیگابایت"
    assert extract_identity_evidence(variant) == (proposal, key)
    assert post.call_count == 1 and AIResult.objects.get(cache_key=key).status == "valid"
    request = post.call_args.kwargs["json"]
    assert request["model"] == "google/gemma-4-31b-it:free"
    assert request["provider"] == {
        "require_parameters": True,
        "allow_fallbacks": False,
        "max_price": {"prompt": 0, "completion": 0, "request": 0, "image": 0},
    }
    assert "models" not in request and not post.call_args.kwargs["allow_redirects"]
    variant.refresh_from_db()
    assert (
        variant.attributes == before
        and variant.product_id is None
        and CatalogProduct.objects.count() == 0
    )


def test_no_explicit_package_means_no_api_call(source, record, free_configuration, monkeypatch):
    record["attributes"] = {"storage_gb": 256}
    variant = ingest_record(source, record)[0]
    post = Mock(side_effect=AssertionError("Unknown package cannot be extracted from silence."))
    monkeypatch.setattr("matching.llm.requests.post", post)
    proposal, key = extract_identity_evidence(variant, ["package"])
    assert proposal["fields"] == {} and key is None and not post.called


@pytest.mark.parametrize("include_existing", [False, True])
def test_extraction_cache_reuses_identity_across_price_changes_but_not_new_quotes(
    source, record, free_configuration, monkeypatch, include_existing
):
    observed_at = timezone.now() - timedelta(minutes=3)
    variant = ingest_record(source, record, observed_at=observed_at)[0]
    _, permitted, _ = extraction_payload(variant, include_existing=include_existing)
    post = Mock(return_value=response({"claims": list(permitted.values())}))
    monkeypatch.setattr("matching.llm.requests.post", post)
    initial, key = extract_identity_evidence(variant, include_existing=include_existing)
    assert key is not None and post.call_count == 1

    record["variants"][0]["price"] = 20
    repriced = ingest_record(source, record, observed_at=observed_at + timedelta(minutes=1))[0]
    assert (repriced.pk, repriced.revision, repriced.identity_hash) == (
        variant.pk,
        variant.revision,
        variant.identity_hash,
    )
    cached, cached_key = extract_identity_evidence(repriced, include_existing=include_existing)
    assert cached_key == key and post.call_count == 1
    assert cached["fields"] == initial["fields"]
    assert cached["evidence"] == initial["evidence"]
    assert cached["source"]["content_hash"] != initial["source"]["content_hash"]
    assert AIResult.objects.filter(status="valid").count() == 1

    # Use a new raw spelling of the same capacity without changing normalized identity.
    storage_label = next(iter(record["attributes"]))
    record["attributes"][storage_label] = "256 GB"
    corrected = ingest_record(source, record, observed_at=observed_at + timedelta(minutes=2))[0]
    assert (corrected.pk, corrected.revision, corrected.identity_hash) == (
        variant.pk,
        variant.revision,
        variant.identity_hash,
    )
    _, corrected_claims, _ = extraction_payload(corrected, include_existing=include_existing)
    post.return_value = response({"claims": list(corrected_claims.values())})
    refreshed, refreshed_key = extract_identity_evidence(
        corrected, include_existing=include_existing
    )
    assert refreshed["fields"] == initial["fields"]
    assert refreshed["evidence"]["storage_gb"]["quote"] == "256 GB"
    assert refreshed["source"]["content_hash"] != cached["source"]["content_hash"]
    assert refreshed_key != key and post.call_count == 2
    assert AIResult.objects.filter(status="valid").count() == 2


def test_multi_variant_page_never_uses_sibling_or_unscoped_properties(
    source, record, free_configuration, monkeypatch
):
    record["variants"].append(
        {
            "external_id": "sku-two",
            "price": 12,
            "currency": "IRT",
            "attributes": {"حافظه داخلی": "512 GB"},
        }
    )
    first, second = ingest_record(source, record)
    post = Mock(
        side_effect=AssertionError("Conflicting parent/sibling evidence must not lead to a call.")
    )
    monkeypatch.setattr("matching.llm.requests.post", post)
    proposal, key = extract_identity_evidence(first, ["storage_gb", "package"])
    assert proposal["fields"] == {} and key is None and not post.called
    _, claims, _ = extraction_payload(second, ["storage_gb", "package"])
    assert list(claims.values()) == [
        {
            "field": "storage_gb",
            "value": 512,
            "source_path": "/variants/1/attributes/حافظه داخلی",
            "quote": "512 GB",
        }
    ]


def test_conflicts_and_disputed_evidence_cannot_be_selected(source, record):
    record["attributes"] = {"حافظه داخلی": "256 GB"}
    record["_retailer_evidence"] = {
        "properties": [
            {"label": "storage_gb", "value": "512 GB"},
            {"label": "نوع بسته بندی", "value": "استاندارد"},
        ],
        "field_evidence": {"package": {"status": "conflict"}},
    }
    variant = ingest_record(source, record)[0]
    _, permitted, _ = extraction_payload(variant, ["storage_gb", "package"])
    assert not permitted


@pytest.mark.parametrize(
    "change",
    [
        {"value": 512},
        {"value": True},
        {"quote": "256 GB"},
        {"source_path": "/variants/9/attributes/storage_gb"},
        {"field": "price"},
        {"extra": "untrusted"},
    ],
)
def test_validator_rejects_unverified_claims(change):
    claim = {
        "field": "storage_gb",
        "value": 256,
        "source_path": "/attributes/storage_gb",
        "quote": "۲۵۶ گیگابایت",
    }
    permitted = {(claim["field"], claim["source_path"]): claim}
    with pytest.raises(ValueError):
        validate_claims({"claims": [{**claim, **change}]}, permitted)
    with pytest.raises(ValueError):
        validate_claims({"claims": [claim, claim]}, permitted)


def test_free_model_and_credentials_required(free_configuration, monkeypatch):
    post = Mock(side_effect=AssertionError("Invalid model configuration cannot call the provider."))
    monkeypatch.setattr("matching.llm.requests.post", post)
    free_configuration.LLM_MODEL = "google/gemma-4-31b-it"
    with pytest.raises(AdjudicationUnavailable, match="llm_free_model_required"):
        adjudicate(None, [])
    free_configuration.LLM_MODEL = "openrouter/free"
    with pytest.raises(AdjudicationUnavailable, match="llm_free_model_required"):
        adjudicate(None, [])
    free_configuration.LLM_API_KEY = ""
    with pytest.raises(AdjudicationUnavailable, match="llm_credentials_missing"):
        adjudicate(None, [])
    assert not post.called


def test_live_records_cannot_use_a_paid_compatible_endpoint(
    source, record, free_configuration, monkeypatch
):
    variant = ingest_record(source, record)[0]
    free_configuration.LLM_BASE_URL = "https://api.openai.com/v1"
    free_configuration.LLM_MODEL = "paid-model"
    post = Mock(side_effect=AssertionError("Live matching must never call a paid provider."))
    monkeypatch.setattr("matching.llm.requests.post", post)
    with pytest.raises(AdjudicationUnavailable, match="llm_free_provider_required"):
        adjudicate(variant, [])
    with pytest.raises(AdjudicationUnavailable, match="llm_free_provider_required"):
        extract_identity_evidence(variant)
    assert not post.called


@pytest.mark.parametrize(
    "status, reason", [(429, "llm_rate_limited"), (200, "llm_provider_error_or_invalid_schema")]
)
def test_provider_error_and_invalid_claim_fall_back(
    source, record, free_configuration, monkeypatch, status, reason
):
    variant = ingest_record(source, record)[0]
    mocked = response(
        {
            "claims": [
                {
                    "field": "storage_gb",
                    "value": 512,
                    "source_path": "/attributes/storage_gb",
                    "quote": "fake",
                }
            ]
        },
        status,
    )
    monkeypatch.setattr("matching.llm.requests.post", Mock(return_value=mocked))
    with pytest.raises(AdjudicationUnavailable, match=reason):
        extract_identity_evidence(variant)
    assert AIResult.objects.get().status == "invalid"
    mocked.close.assert_called_once()


def test_schema_enabled_for_supporting_free_model(source, record, free_configuration, monkeypatch):
    free_configuration.LLM_MODEL = "baidu/ernie-5.5-flash-preview:free"
    free_configuration.LLM_RESPONSE_FORMAT = "json_schema"
    variant = ingest_record(source, record)[0]
    post = Mock(return_value=response({"claims": []}))
    monkeypatch.setattr("matching.llm.requests.post", post)
    assert extract_identity_evidence(variant)[0]["fields"] == {}
    spec = post.call_args.kwargs["json"]["response_format"]
    assert spec["type"] == "json_schema" and spec["json_schema"]["strict"] is True


def test_adjudication_respects_category_identity_with_source_candidates(
    source, record, free_configuration, monkeypatch
):
    Category.objects.create(slug="clothing", name="Clothing")
    record.update(
        category="clothing",
        attributes={
            "garment_type": "t-shirt",
            "size": "M",
            "size_system": "alpha",
            "colorway": "blue",
        },
    )
    variant = ingest_record(source, record)[0]
    record.update(external_id="second", url="https://shop.example/product/second")
    record["attributes"] = {**record["attributes"], "size": "L"}
    candidate = ingest_record(source, record)[0]
    result = {
        "decision": "reject",
        "candidate_id": candidate.pk,
        "confidence": 0.8,
        "evidence": ["Selected sizes differ."],
    }
    post = Mock(return_value=response(result))
    monkeypatch.setattr("matching.llm.requests.post", post)
    assert adjudicate(variant, [candidate])[0] == result
    messages = post.call_args.kwargs["json"]["messages"]
    assert PROMPT_VERSION == "identity-adjudication-v2"
    assert all(
        key in messages[0]["content"]
        for key in ("size_system", "colorway", "registry", "activation")
    )
    payload = json.loads(messages[1]["content"])
    assert payload["candidates"][0]["id"] == candidate.pk
    assert (
        payload["variant"]["attributes"]["size"] != payload["candidates"][0]["attributes"]["size"]
    )
    assert CatalogProduct.objects.count() == 0


def test_exact_v2_extra_fields_require_selected_valid_labeled_evidence(source, record):
    record["attributes"] = {"وضعیت فعال سازی": "اکتیو", "storage_gb": 256}
    record["variants"][0]["attributes"] = {
        "وضعیت رجیستری": "رجیستر شده",
        "gtin13": "1234567890123",
        "sim configuration": "unknown scheme",
    }
    variant = ingest_record(source, record)[0]
    _, permitted, _ = extraction_payload(
        variant, ["registration", "activation", "gtin", "sim_configuration"]
    )
    assert list(permitted.values()) == [
        {
            "field": "registration",
            "value": "registered",
            "source_path": "/variants/0/attributes/وضعیت رجیستری",
            "quote": "رجیستر شده",
        }
    ]


def test_legacy_demo_extraction_retains_original_field_whitelist(source, record):
    source.store.is_demo = True
    source.store.save(update_fields=["is_demo"])
    record["variants"][0]["attributes"] = {"وضعیت رجیستری": "رجیستر شده"}
    variant = ingest_record(source, record)[0]
    _, permitted, _ = extraction_payload(variant, ["registration"])
    assert not permitted


def test_individually_valid_but_incompatible_exact_fields_are_not_proposed(source, record):
    record["variants"][0].update(sim_count=1, sim_configuration="dual_sim")
    variant = ingest_record(source, record)[0]
    _, permitted, _ = extraction_payload(variant, ["sim_count", "sim_configuration"])
    assert not permitted


def test_llm_extracts_explicit_selected_description_with_complete_verbatim_quote(
    source, record, free_configuration, monkeypatch
):
    record["attributes"] = {}
    storage = "حافظه داخلی این دستگاه ۲۵۶ گیگابایت است."
    registration = "این گوشی بدون رجیستری عرضه می‌شود."
    record["variants"][0]["_selected_text"] = [
        {"source": "schema.product.description", "text": storage + "\n" + registration}
    ]
    variant = ingest_record(source, record)[0]
    payload, permitted, _ = extraction_payload(variant, ["storage_gb", "registration"])
    assert not permitted
    assert payload["selected_text"][0]["text"] == storage + "\n" + registration
    path = payload["selected_text"][0]["source_path"]
    claims = [
        {"field": "storage_gb", "value": 256, "source_path": path, "quote": storage},
        {
            "field": "registration",
            "value": "unregistered",
            "source_path": path,
            "quote": registration,
        },
    ]
    post = Mock(return_value=response({"claims": claims}))
    monkeypatch.setattr("matching.llm.requests.post", post)
    proposal, _ = extract_identity_evidence(variant, ["storage_gb", "registration"])
    assert proposal["fields"] == {"storage_gb": 256, "registration": "unregistered"}
    assert proposal["evidence"]["registration"]["quote"] == registration
    variant.refresh_from_db()
    assert "storage_gb" not in variant.attributes and "registration" not in variant.attributes
    assert variant.product_id is None


@pytest.mark.parametrize(
    "change",
    [
        {"value": 512},
        {"quote": "۲۵۶ گیگابایت"},
        {"source_path": "/variants/1/_selected_text/0/text"},
    ],
)
def test_selected_description_rejects_hallucination_cropped_or_sibling_quote(
    source, record, change
):
    record["attributes"] = {}
    quote = "حافظه داخلی این دستگاه ۲۵۶ گیگابایت است."
    record["variants"][0]["_selected_text"] = [
        {"source": "schema.product.description", "text": quote}
    ]
    variant = ingest_record(source, record)[0]
    payload, permitted, _ = extraction_payload(variant, ["storage_gb"])
    claim = {
        "field": "storage_gb",
        "value": 256,
        "source_path": payload["selected_text"][0]["source_path"],
        "quote": quote,
        **change,
    }
    with pytest.raises(ValueError):
        validate_claims(
            {"claims": [claim]},
            permitted,
            variant=variant,
            selected_text=payload["selected_text"],
            missing_fields=payload["missing_fields"],
        )


@pytest.mark.parametrize(
    "text",
    [
        "اگر این گوشی رجیستر شده باشد، قابل استفاده است.",
        "این گوشی با رجیستری یا بدون رجیستری قابل انتخاب است.",
        "این گوشی بدون رجیستری عرضه می‌شود. این گوشی با رجیستری عرضه می‌شود.",
    ],
)
def test_ambiguous_or_conflicting_descriptions_cannot_propose_registration(source, record, text):
    record["attributes"] = {}
    record["variants"][0]["_selected_text"] = [
        {"source": "schema.product.description", "text": text}
    ]
    variant = ingest_record(source, record)[0]
    payload, permitted, _ = extraction_payload(variant, ["registration"])
    assert not permitted and not payload.get("selected_text")


def test_selected_description_cannot_leak_from_a_sibling_or_parent(source, record):
    record["attributes"] = {}
    block = {
        "source": "schema.product.description",
        "text": "حافظه داخلی این دستگاه ۲۵۶ گیگابایت است.",
    }
    record["_selected_text"] = [block]
    record["variants"][0]["_selected_text"] = [block]
    record["variants"].append({"external_id": "other", "price": 20, "currency": "IRT"})
    variants = ingest_record(source, record)
    other = next(variant for variant in variants if variant.external_id == "other")
    payload, permitted, _ = extraction_payload(other, ["storage_gb"])
    assert not permitted and not payload.get("selected_text")
