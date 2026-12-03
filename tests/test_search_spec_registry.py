import json
from unittest.mock import patch

import pytest
from django.urls import reverse

from catalog.models import (
    CatalogProduct,
    Category,
    Offer,
    RetailerProductPage,
    RetailerVariant,
    Source,
    Store,
)
from catalog.services.search import search_products
from catalog.services.search_registry import (
    compact_schema,
    refresh_search_registry,
    search_registry,
)
from catalog.services.spec_matching import matches_specs


def intent(filters, **kwargs):
    return {
        "sort": "",
        "sort_phrase": "",
        "budget": {"phrase": "", "lower": None, "upper": None},
        "filters": filters,
        "product_terms": "",
        "model_phrase": "",
        "visual_description": "",
        "purpose": "",
        "preference_ids": [],
        "correction": None,
        **kwargs,
    }


def claim(field, value, phrase, op="eq"):
    return {"field": field, "value": value, "phrase": phrase, "operator": op}


def inference(value):
    def call(payload, system, validate, schema, **kwargs):
        assert "spec_fields" in payload and "category_fields" in payload
        return validate(value)

    return call


@pytest.fixture
def market(db, settings, tmp_path):
    settings.DATA_DIR = tmp_path
    settings.CATALOG_DEMO_ENABLED = False
    settings.CATALOG_CLOTHING_ENABLED = False
    settings.CATALOG_NETWORK_ENABLED = False
    settings.SEARCH_LLM_ENABLED = True
    store = Store.objects.create(slug="spec-shop", name="Shop")
    store_source = Source.objects.create(
        store=store, key="spec-shop", base_url="https://shop.example"
    )
    laptop = Category.objects.create(slug="laptop", name="لپ تاپ")
    phone = Category.objects.create(slug="phone", name="گوشی")

    def item(key, category, attributes, *, linked=True):
        title = f"{category.name} Example {key}"
        product = (
            CatalogProduct.objects.create(
                category=category,
                title=title,
                brand="example",
                model=key,
                attributes=attributes,
                identity_key=key,
            )
            if linked
            else None
        )
        page = RetailerProductPage.objects.create(
            source=store_source, external_id=key, url=f"https://shop.example/{key}"
        )
        variant = RetailerVariant.objects.create(
            page=page,
            product=product,
            category=category,
            external_id="one",
            title=title,
            brand="example",
            model=key,
            attributes=attributes,
            identity_hash=key,
        )
        offer = Offer.objects.create(
            variant=variant, seller=store, price_toman=50_000_000, registration="registered"
        )
        return product if linked else offer

    return laptop, phone, item


def test_gpu_ram_are_filters_not_the_laptop_model_and_chips_are_editable(client, market):
    laptop, _, item = market
    wanted = item("one", laptop, {"ram_gb": 8, "gpu": "NVIDIA GeForce RTX 4090 Laptop GPU"})
    item("ti", laptop, {"ram_gb": 8, "gpu": "RTX 4090 Ti"})
    item("wrongram", laptop, {"ram_gb": 16, "gpu": "RTX 4090"})
    item("unknown", laptop, {"ram_gb": 8})
    unlinked = item("unlinked", laptop, {"ram_gb": 8, "gpu": "RTX4090"}, linked=False)
    item("unlinkedti", laptop, {"ram_gb": 8, "gpu": "RTX4090 Ti"}, linked=False)
    query = "لپ تاپ با رم 8 و گرافیم RTX 4090"
    value = intent(
        [
            claim("category", "laptop", "لپ تاپ"),
            claim("ram_gb", 8, "رم 8"),
            claim("gpu", "rtx 4090", "گرافیم rtx 4090"),
        ],
        product_terms="لپ تاپ",
    )
    with patch(
        "catalog.services.query_intent._search_inference", side_effect=inference(value)
    ) as model:
        result = search_products(query)
        response = client.get(reverse("search"), {"q": query})
    assert model.call_count == 2
    assert list(result) == [wanted]
    assert [offer.pk for offer in result.source_offers] == [unlinked.pk]
    assert not result.model_query
    assert result.search_filters["gpu"] == "rtx 4090"
    assert result.search_filters["ram_gb"] == 8
    chips = {chip["key"]: chip for chip in response.context["query_filter_chips"]}
    assert chips["gpu"]["fields"][0].name == "gpu"
    assert chips["ram_gb"]["value"] == 8


def test_camera_and_battery_numeric_ranges_require_recorded_values(market):
    _, phone, item = market
    wanted = item("ok", phone, {"main_camera_mp": 48, "battery_mah": 5000})
    item("boundary", phone, {"main_camera_mp": 20, "battery_mah": 6000})
    item("missing", phone, {"battery_mah": 6000})
    item("lowbattery", phone, {"main_camera_mp": 48, "battery_mah": 4000})
    tablet = Category.objects.create(slug="tablet", name="تبلت")
    item("tablet-match", tablet, {"main_camera_mp": 48, "battery_mah": 5000})
    query = "گوشی دوربین بالای 20 مگا پیکسل باتری حداقل 5000 میلی آمپر ساعت"
    value = intent(
        [
            claim("main_camera_mp", 20, "دوربین بالای 20 مگا پیکسل", "gt"),
            claim("battery_mah", 5000, "باتری حداقل 5000 میلی آمپر ساعت", "gte"),
        ],
        product_terms="گوشی",
    )
    with patch("catalog.services.query_intent._search_inference", side_effect=inference(value)):
        result = search_products(query)
    assert list(result) == [wanted]
    assert result.search_filters["main_camera_mp_gt"] == 20
    assert result.search_filters["battery_mah_gte"] == 5000
    assert result.search_filters["category"] == "phone"


def test_gpu_code_does_not_become_laptop_model_if_llm_is_unavailable(market):
    with patch("catalog.services.query_intent._search_inference", return_value={}):
        result = search_products("لپ تاپ با رم 8 و گرافیم RTX 4090")
    assert not result.model_query


def test_observed_registry_is_cached_on_disk_without_database_scan_per_query(
    market, settings, django_assert_num_queries
):
    _, phone, item = market
    item(
        "new-technical",
        phone,
        {"gpu": "Adreno 740", "part_number": "internal", "raw_vendor_key": "untyped"},
    )
    refresh_search_registry(force=True)
    with django_assert_num_queries(0):
        registry = search_registry()
        schema = compact_schema(registry)
    assert "gpu" in registry["phone"]
    assert "part_number" not in schema["spec_fields"]
    assert "raw_vendor_key" not in schema["spec_fields"]
    assert "network" not in registry and "clothing" not in registry
    assert "gpu" in schema["category_fields"]["laptop"]
    assert len(json.dumps(schema, ensure_ascii=False)) < 10_000


def test_component_codes_do_not_merge_different_suffixes():
    registry = search_registry()
    assert matches_specs(
        "laptop", {"gpu": "Nvidia RTX 4090 Laptop GPU"}, {"gpu": "rtx4090"}, {}, registry
    )
    assert not matches_specs("laptop", {"gpu": "RTX 4090 Ti"}, {"gpu": "rtx 4090"}, {}, registry)
    assert matches_specs(
        "laptop", {"cpu": "Intel Core i7-13700H"}, {"cpu": "i7 13700h"}, {}, registry
    )
    assert not matches_specs(
        "laptop", {"cpu": "Intel Core i7-13700HX"}, {"cpu": "i7 13700h"}, {}, registry
    )

def test_llm_gpu_family_query_matches_multiple_recorded_skus(client, market):
    laptop, _, item = market
    first = item("first", laptop, {"gpu": "NVIDIA GeForce RTX 4050 Laptop GPU"})
    second = item("second", laptop, {"gpu": "RTX 4090 Ti"})
    third = item("third", laptop, {"gpu": "NVIDIA GeForce RTX"})
    raw = item("raw", laptop, {"gpu": "RTX4060"}, linked=False)
    item("gtx", laptop, {"gpu": "GTX 1650"})
    item("unknown", laptop, {})
    item("ambiguous", laptop, {"gpu": "RTX 4060 / GTX 1650"})
    query = "\u0644\u067e \u062a\u0627\u067e \u0628\u0627 \u06af\u0631\u0627\u0641\u06cc\u06a9 RTX"
    value = intent([
        claim("category", "laptop", "\u0644\u067e \u062a\u0627\u067e"),
        claim("gpu", "rtx", "\u06af\u0631\u0627\u0641\u06cc\u06a9 rtx"),
    ])
    with patch("catalog.services.query_intent._search_inference", side_effect=inference(value)):
        result = search_products(query)
        response = client.get(reverse("search"), {"q": query})
    assert {p.pk for p in result} == {first.pk, second.pk, third.pk}
    assert [o.pk for o in result.source_offers] == [raw.pk]
    assert result.search_filters["gpu"] == "rtx"
    assert response.status_code == 200
    assert response.context["display_total_result_count"] == 4


def test_gpu_family_matching_does_not_weaken_exact_model_or_other_specs():
    registry = search_registry()
    for gpu in ("RTX 4050", "NVIDIA GeForce RTX 4090 Ti", "RTX4060", "NVIDIA GeForce RTX"):
        assert matches_specs("laptop", {"gpu": gpu}, {"gpu": "rtx"}, {}, registry)
    for gpu in ("GTX 1650", "Intel Iris Xe", "unknown", "RTX 4060 / GTX 1650"):
        assert not matches_specs("laptop", {"gpu": gpu}, {"gpu": "rtx"}, {}, registry)
    assert not matches_specs("laptop", {"gpu": "RTX 4090 Ti"}, {"gpu": "rtx 4090"}, {}, registry)
