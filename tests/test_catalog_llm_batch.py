import json
from unittest.mock import Mock

import pytest

from catalog.models import AIResult, CatalogProduct, Category, Source, Store
from ingestion.services import ingest_record
from matching.catalog_llm_batch import analyze_batched_catalog

pytestmark = pytest.mark.django_db


@pytest.fixture
def variants(settings):
    Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(slug="batch-shop", name="Shop")
    source = Source.objects.create(
        key="batch-source", store=store, base_url="https://shop.example", adapter="jsonld"
    )
    settings.LLM_PROVIDER = "auto"
    settings.LLM_API_KEY = "test-only"
    settings.LLM_BASE_URL = "https://openrouter.ai/api/v1"
    settings.LLM_MODEL = "example/model:free"
    settings.LLM_RESPONSE_FORMAT = "json_schema"
    settings.CATALOG_LLM_BATCH_SIZE = 4
    settings.CATALOG_LLM_DAILY_REQUEST_LIMIT = 10
    settings.CATALOG_LLM_REQUESTS_PER_RUN = 3
    return [
        ingest_record(
            source,
            {
                "external_id": str(index),
                "url": f"https://shop.example/{index}",
                "category": "phone",
                "title": "Phone",
                "brand": "example",
                "model": f"x{index}",
                "attributes": {"حافظه داخلی": f"{storage} گیگابایت"},
                "variants": [{"external_id": "sku", "price": 100, "currency": "IRT"}],
            },
        )[0]
        for index, storage in enumerate((128, 256, 512, 1024))
    ]


def provider_response(result, status=200):
    response = Mock(status_code=status)
    response.iter_content.return_value = [
        json.dumps(
            {
                "choices": [{"message": {"content": json.dumps(result)}}],
                "usage": {"total_tokens": 50},
            }
        ).encode()
    ]
    return response


def valid_batch(*args, **kwargs):
    request = kwargs["json"]
    assert request["model"].endswith(":free")
    assert not request["provider"]["allow_fallbacks"]
    assert set(request["provider"]["max_price"].values()) == {0}
    items = json.loads(request["messages"][1]["content"])["items"]
    for item in items:
        assert "variant_id" not in item and "snapshot_content_hash" not in item
        assert "identity_hash" not in item and "revision" not in item
    return provider_response(
        {"items": [{"id": item["id"], "claims": item["permitted_evidence"]} for item in items]}
    )


def test_batch_combines_items_and_reuses_cache_on_resume(variants, monkeypatch):
    post = Mock(side_effect=valid_batch)
    monkeypatch.setattr("matching.llm.requests.post", post)
    first = analyze_batched_catalog(batch_size=3, max_requests=1)
    assert first["requests"] == 1 and first["submitted_items"] == 3
    assert first["processed"] == 3 and first["remaining"] == 1
    assert first["status"] == "llm_run_request_limit"
    assert post.call_count == 1
    resumed = analyze_batched_catalog(batch_size=3, max_requests=1)
    assert resumed["cached_items"] == 3 and resumed["requests"] == 1
    assert resumed["processed"] == 4 and resumed["remaining"] == 0
    assert AIResult.objects.filter(status="batch_valid").count() == 2
    assert AIResult.objects.filter(status="valid").count() == 4
    assert post.call_count == 2
    assert not CatalogProduct.objects.exists()


def test_daily_cap_applies_across_runs(variants, settings, monkeypatch):
    settings.CATALOG_LLM_DAILY_REQUEST_LIMIT = 1
    post = Mock(side_effect=valid_batch)
    monkeypatch.setattr("matching.llm.requests.post", post)
    report = analyze_batched_catalog(batch_size=2)
    assert report["requests"] == 1 and report["remaining"] == 2
    assert report["status"] == "llm_daily_request_limit"
    again = analyze_batched_catalog(batch_size=2)
    assert again["cached_items"] == 2 and again["requests"] == 0
    assert again["status"] == "llm_daily_request_limit"
    assert post.call_count == 1


def test_rate_limit_consumes_request_and_pauses_later_runs(variants, monkeypatch):
    post = Mock(return_value=provider_response({}, status=429))
    monkeypatch.setattr("matching.llm.requests.post", post)
    report = analyze_batched_catalog(batch_size=2)
    assert report["status"] == "llm_rate_limited" and report["requests"] == 1
    assert report["last_variant_id"] == 0 and report["remaining"] == len(variants)
    again = analyze_batched_catalog(batch_size=2)
    assert again["status"] == "llm_rate_limit_cooldown" and again["requests"] == 0
    assert AIResult.objects.filter(status="batch_rate_limited").count() == 1
    assert post.call_count == 1


def test_a_claim_from_another_item_is_rejected_independently(variants, monkeypatch):
    def mixed(*args, **kwargs):
        items = json.loads(kwargs["json"]["messages"][1]["content"])["items"]
        return provider_response(
            {
                "items": [
                    {"id": items[0]["id"], "claims": items[1]["permitted_evidence"]},
                    {"id": items[1]["id"], "claims": items[1]["permitted_evidence"]},
                ]
            }
        )

    monkeypatch.setattr("matching.llm.requests.post", mixed)
    report = analyze_batched_catalog(limit=2, batch_size=2)
    assert report["invalid_items"] == 1 and report["verified_claims"] == 1
    assert report["status"] == "partial"
    assert AIResult.objects.filter(status="valid").count() == 1


def test_input_limit_prevents_request(variants, settings, monkeypatch):
    settings.CATALOG_LLM_MAX_BATCH_CHARS = 20
    post = Mock(side_effect=AssertionError("Oversize prompt reached provider"))
    monkeypatch.setattr("matching.llm.requests.post", post)
    report = analyze_batched_catalog()
    assert report["oversize_items"] == len(variants)
    assert report["requests"] == 0 and not AIResult.objects.exists()
