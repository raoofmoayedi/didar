import json
from io import StringIO

import pytest
from django.core.management import call_command

from catalog.models import (
    CatalogProduct,
    Category,
    Offer,
    RetailerProductPage,
    RetailerVariant,
    ReviewTask,
    Source,
    Store,
)
from catalog.services.pricing import (
    catalog_price_summaries,
    catalog_sellers,
    eligible_offers,
    price_summaries,
    price_summary,
)
from catalog.services.search import search_products
from matching.llm import AdjudicationUnavailable, adjudicate
from matching.tasks import match_pending_variants


@pytest.mark.django_db
def test_crawl_status_counts_enabled_real_sources_across_adapters():
    expected = []
    for adapter in ("jsonld", "phone-jsonld", "technolife", "farnaa", "import"):
        store = Store.objects.create(slug=adapter, name=adapter)
        source = Source.objects.create(
            store=store,
            key=adapter,
            adapter=adapter,
            base_url=f"https://{adapter}.example",
        )
        expected.append(source.key)
    for label, store_options, enabled in (
        ("disabled-source", {}, False),
        ("inactive-store", {"is_active": False}, True),
        ("demo-store", {"is_demo": True}, True),
    ):
        store = Store.objects.create(slug=label, name=label, **store_options)
        Source.objects.create(
            store=store,
            key=label,
            adapter="phone-jsonld",
            enabled=enabled,
            base_url=f"https://{label}.example",
        )

    output = StringIO()
    call_command("crawl_status", stdout=output)
    report = json.loads(output.getvalue())

    assert report["active_live_sources"] == len(expected)
    assert {
        source["source"]
        for source in report["sources"]
        if source["enabled"] and not source["is_demo"]
    } == set(expected)
    assert all(source["last_run"] is None for source in report["sources"])
    assert report["entire_store_catalog_verified"] is False


@pytest.mark.parametrize(
    "endpoint",
    ["https://[", "https://api.example:invalid/v1", "https://api.example:65536/v1", None],
)
def test_malformed_llm_endpoint_is_reported_as_unavailable(settings, monkeypatch, endpoint):
    settings.LLM_API_KEY = "test-only"
    settings.LLM_MODEL = "test-model"
    settings.LLM_BASE_URL = endpoint

    def no_request(*args, **kwargs):
        pytest.fail("An invalid configured endpoint must not make an HTTP request")

    monkeypatch.setattr("matching.llm.requests.post", no_request)
    with pytest.raises(AdjudicationUnavailable, match="llm_endpoint_invalid"):
        adjudicate(None, [])


@pytest.mark.django_db
def test_invalid_llm_endpoint_preserves_review_fallback_for_the_whole_batch(settings, monkeypatch):
    settings.LLM_API_KEY = "test-only"
    settings.LLM_MODEL = "test-model"
    settings.LLM_BASE_URL = "https://["
    category = Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(slug="llm-fallback", name="LLM fallback")
    source = Source.objects.create(store=store, key="llm-fallback", adapter="import")
    identity = {
        "category": category,
        "title": "Example X100",
        "brand": "example",
        "model": "x100",
        "attributes": {"storage_gb": 128, "ram_gb": 8, "package": "standard"},
    }
    product = CatalogProduct.objects.create(**identity, identity_key="llm-fallback")
    variants = []
    for number in range(2):
        page = RetailerProductPage.objects.create(
            source=source, external_id=str(number), url=f"https://shop.example/{number}"
        )
        variants.append(
            RetailerVariant.objects.create(
                **identity, page=page, external_id="sku", identity_hash=f"fallback-{number}"
            )
        )

    def no_request(*args, **kwargs):
        pytest.fail("An invalid configured endpoint must not make an HTTP request")

    monkeypatch.setattr("matching.llm.requests.post", no_request)
    monkeypatch.setattr("matching.services.load_model", lambda: None)
    result = match_pending_variants(variant_ids=[variant.pk for variant in variants], limit=2)

    assert result == {"processed": 2, "selected": 2}
    assert (
        ReviewTask.objects.filter(
            reason="exact_identity_incomplete", suggested_product=product, status="pending"
        ).count()
        == 2
    )
    for variant in variants:
        variant.refresh_from_db()
        assert variant.status == "review" and variant.product_id is None
        assert variant.reviews.get().evidence["matching_method"] == "deterministic"
        assert "llm_status" not in variant.reviews.get().evidence
        assert not variant.decisions.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("registration", ["registered", "unknown"])
def test_inactive_source_store_cannot_publish_an_active_merchants_price(registration):
    category = Category.objects.create(slug="phone", name="Phone")
    platform = Store.objects.create(slug="platform", name="Source platform")
    seller = Store.objects.create(slug="seller", name="Separate active seller")
    source = Source.objects.create(store=platform, key="platform", base_url="https://shop.example")
    page = RetailerProductPage.objects.create(
        source=source, external_id="one", url="https://shop.example/1"
    )
    identity = {
        "category": category,
        "title": "Example X100",
        "brand": "example",
        "model": "x100",
        "attributes": {"storage_gb": 128, "package": "standard"},
    }
    product = CatalogProduct.objects.create(**identity, identity_key="platform-phone")
    variant = RetailerVariant.objects.create(
        **identity, page=page, external_id="sku", identity_hash="platform-phone", product=product
    )
    Offer.objects.create(variant=variant, seller=seller, price_toman=100, registration=registration)
    assert price_summary(product, registration="any")["min_price"] == 100
    assert catalog_price_summaries([product])[product.pk]["min_price"] == 100
    assert search_products("X100", mode="lexical")[0].min_price == 100

    platform.is_active = False
    platform.save(update_fields=["is_active"])

    assert not eligible_offers(product, registration="any").exists()
    summary = price_summary(product, registration="any")
    assert summary["min_price"] is None and summary["store_count"] == 0
    assert price_summaries([product], registration="any") == {}
    assert catalog_price_summaries([product]) == {}
    assert catalog_sellers([product]) == {}
    results = search_products("X100", mode="lexical")
    assert len(results) == 1 and results[0].pk == product.pk
    assert results[0].min_price is None and results[0].store_count == 0
