from types import SimpleNamespace

import pytest

from catalog.models import BaseProduct, Category, ReviewTask, Source, Store
from ingestion.services import ingest_record
from matching.tasks import analyze_current_catalog

pytestmark = pytest.mark.django_db


@pytest.fixture
def variants():
    category = Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(slug="llm-full-catalog", name="Seller")
    source = Source.objects.create(
        store=store, key="llm-full-source", adapter="jsonld", base_url="https://shop.example"
    )
    result = []
    for number in range(3):
        record = {
            "external_id": str(number),
            "url": f"https://shop.example/{number}",
            "category": "phone",
            "title": "Phone",
            "brand": "example",
            "model": f"x{number}",
            "attributes": {"storage_gb": 128},
            "variants": [{"external_id": "sku", "price": 100, "currency": "IRT"}],
        }
        result.append(ingest_record(source, record)[0])
    product = BaseProduct.objects.create(
        category=category,
        title=result[1].title,
        brand=result[1].brand,
        model=result[1].model,
        attributes=result[1].attributes,
        identity_key=result[1].identity_hash,
    )
    result[1].product = product
    result[1].status = "matched"
    result[1].save(update_fields=["product", "status"])
    result[2].status = "review"
    result[2].save(update_fields=["status"])
    ReviewTask.objects.create(variant=result[2], reason="fixture", status="deferred")
    return result


def test_catalog_analysis_without_key_reports_all_current_records_without_model_calls(
    variants, settings, monkeypatch
):
    settings.LLM_API_KEY = ""
    settings.LLM_MODEL = "example/test:free"
    monkeypatch.setattr(
        "matching.llm.requests.post", lambda *a, **k: pytest.fail("Unexpected provider call")
    )
    result = analyze_current_catalog()
    assert result["selected"] == len(variants)
    assert result["processed"] == result["model_evaluated"] == 0
    assert result["status"] == "llm_credentials_missing"


def test_full_catalog_analysis_includes_matched_and_deferred_skus(variants, settings, monkeypatch):
    settings.LLM_API_KEY = "test-only"
    settings.LLM_BASE_URL = "https://openrouter.ai/api/v1"
    settings.LLM_MODEL = "example/test:free"
    settings.LLM_ANALYZE_ALL_PRODUCTS = False
    matches, analyses = [], []

    def match(variant, *, use_llm, full_llm_analysis):
        assert use_llm and full_llm_analysis
        matches.append(variant.pk)
        return SimpleNamespace(
            evidence={
                "llm_extracted_evidence": {"fields": {"storage_gb": 128}},
                "llm_extraction_cache_key": "pending-fixture",
            }
        )

    def extract(variant, *, include_existing):
        assert include_existing
        analyses.append(variant.pk)
        return {"fields": {"storage_gb": 128}}, f"fixture-{variant.pk}"

    monkeypatch.setattr("matching.services.match_variant", match)
    monkeypatch.setattr("matching.llm.extract_identity_evidence", extract)
    report = analyze_current_catalog()
    assert matches == [variants[0].pk]
    assert analyses == [variants[1].pk, variants[2].pk]
    assert report["selected"] == report["processed"] == report["model_evaluated"] == 3
    assert report["verified_claims"] == 3 and report["remaining"] == 0


def test_rate_limit_leaves_later_records_for_resume(variants, settings, monkeypatch):
    from matching.llm import AdjudicationUnavailable

    settings.LLM_API_KEY = "test-only"
    settings.LLM_BASE_URL = "https://openrouter.ai/api/v1"
    settings.LLM_MODEL = "example/test:free"
    monkeypatch.setattr(
        "matching.services.match_variant",
        lambda *a, **k: SimpleNamespace(
            evidence={"llm_extracted_evidence": {"fields": {}}, "llm_extraction_cache_key": "first"}
        ),
    )

    def limited(*args, **kwargs):
        raise AdjudicationUnavailable("llm_rate_limited")

    monkeypatch.setattr("matching.llm.extract_identity_evidence", limited)
    report = analyze_current_catalog()
    assert report["status"] == "llm_rate_limited"
    assert report["processed"] == 1 and report["remaining"] == 2
    assert report["last_variant_id"] == variants[0].pk
