from unittest.mock import patch

import pytest
from bs4 import BeautifulSoup
from django.urls import reverse

from catalog.models import (
    CatalogProduct,
    Category,
    InteractionEvent,
    Offer,
    ProductRating,
    RetailerProductPage,
    RetailerVariant,
    Source,
    Store,
)
from catalog.profiles import normalize_text
from catalog.services.query_intent import interpret_search_controls
from catalog.services.search import search_products
from catalog.services.sort_intent import extract_sort


def model_controls(sort="", phrase="", budget=None):
    return {
        "sort": sort,
        "sort_phrase": phrase,
        "budget": budget or {"phrase": "", "lower": None, "upper": None},
    }


def validated_controls(value):
    def inference(payload, prompt, validate, schema, **kwargs):
        return validate(value)

    return inference


@pytest.mark.parametrize(
    ("query", "sort", "phrase", "expected"),
    [
        ("گوشی ارزان", "price_asc", "ارزان", ("گوشی", "price_asc")),
        ("گوشی گرون‌ترین", "price_desc", "گرون ترین", ("گوشی", "price_desc")),
        ("گوشی باکیفیت", "rating", "باکیفیت", ("گوشی", "rating")),
        ("لپ تاپ های ارزان", "price_asc", "های ارزان", ("لپ تاپ", "price_asc")),
        ("air m5 با کیفیت", "rating", "با کیفیت", ("air m5", "rating")),
        ("گوشی گران‌تر از ۲۰ میلیون", "price_desc", "گران تر", ("گوشی گران تر از 20 میلیون", "")),
        ("گوشی ارزان نباشه", "price_asc", "ارزان", ("گوشی ارزان نباشه", "")),
        ("تلویزیون با کیفیت تصویر خوب", "", "", ("تلویزیون با کیفیت تصویر خوب", "")),
        ("رادیو ارزان", "price_asc", "ارزان", ("رادیو", "price_asc")),
    ],
)
def test_sort_phrase_preserves_product_identifiers(query, sort, phrase, expected):
    text = normalize_text(query)
    with patch(
        "catalog.services.query_intent._search_inference",
        side_effect=validated_controls(model_controls(sort, phrase)),
    ) as model:
        assert extract_sort(text, interpret_search_controls(text)) == expected
        model.assert_called_once()


def test_llm_sort_parses_literal_order_without_removing_product():
    query = "گوشی بر اساس نظر خریداران مرتب کن"

    with patch(
        "catalog.services.query_intent._search_inference",
        side_effect=validated_controls(model_controls("rating", "بر اساس نظر خریداران مرتب کن")),
    ):
        assert extract_sort(query, interpret_search_controls(query)) == ("گوشی", "rating")
    with patch(
        "catalog.services.query_intent._search_inference",
        side_effect=validated_controls(model_controls("rating", query)),
    ):
        assert extract_sort(query, interpret_search_controls(query)) == (query, "")


def test_no_hardcoded_sort_when_model_unavailable():
    text = "گوشی ارزان"
    assert extract_sort(text, {}) == (text, "")


@pytest.fixture
def market(db, settings, monkeypatch):
    settings.SEARCH_LLM_ENABLED = True
    responses = {
        "گوشی ارزون": model_controls("price_asc", "ارزون"),
        "گوشی گران": model_controls("price_desc", "گران"),
        "گوشی با کیفیت": model_controls("rating", "با کیفیت"),
    }

    def inference(payload, prompt, validate, schema, **kwargs):
        return validate(responses.get(payload["query"], model_controls()))

    monkeypatch.setattr("catalog.services.query_intent._search_inference", inference)
    settings.CATALOG_DEMO_ENABLED = False
    category = Category.objects.create(slug="phone", name="گوشی")
    store = Store.objects.create(slug="rating-shop", name="Shop")
    source = Source.objects.create(key="rating-shop", store=store, base_url="https://shop.example")
    products = []
    for i, price in enumerate((30_000_000, 20_000_000, 10_000_000)):
        product = CatalogProduct.objects.create(
            category=category,
            title=f"گوشی Example P{i}",
            brand="example",
            model=f"p{i}",
            identity_key=f"sort-{i}",
        )
        page = RetailerProductPage.objects.create(
            source=source, external_id=str(i), url=f"https://shop.example/{i}"
        )
        variant = RetailerVariant.objects.create(
            page=page,
            category=category,
            external_id="one",
            title=product.title,
            brand=product.brand,
            model=product.model,
            product=product,
            identity_hash=f"sort-{i}",
        )
        Offer.objects.create(
            variant=variant, seller=store, price_toman=price, registration="registered"
        )
        products.append(product)
    return products


def test_price_intent_and_dropdown_override(client, market):
    costly, middle, cheap = market
    for query, expected, sort in (
        ("گوشی ارزون", [cheap, middle, costly], "price_asc"),
        ("گوشی گران", [costly, middle, cheap], "price_desc"),
    ):
        result = search_products(query)
        assert list(result) == expected
        assert result.effective_sort == sort
        response = client.get(reverse("search"), {"q": query})
        assert list(response.context["page_obj"]) == expected
        assert (
            BeautifulSoup(response.content, "html.parser").select_one(
                "#filter-sort option[selected]"
            )["value"]
            == sort
        )
        assert response.context["effective_sort"] == sort
        payload = client.get(reverse("api_search"), {"q": query}).json()
        assert payload["sort"] == sort
        assert [item["id"] for item in payload["results"]] == [p.pk for p in expected]
    response = client.get(reverse("search"), {"q": "گوشی گران", "sort": "price_asc"})
    assert list(response.context["page_obj"]) == [cheap, middle, costly]
    result = search_products("گوشی گران", query_overrides=["sort"])
    assert result.effective_sort == "relevance"
    assert set(result) == set(market)


def test_rating_order_uses_real_user_votes_not_views(client, market, django_user_model):
    costly, middle, cheap = market
    first = django_user_model.objects.create_user(username="first")
    second = django_user_model.objects.create_user(username="second")
    ProductRating.objects.create(product=middle, user=first, score=5)
    ProductRating.objects.create(product=middle, user=second, score=4)
    ProductRating.objects.create(product=costly, user=first, score=3)
    InteractionEvent.objects.create(product=cheap, kind="view", session_hash="popular")
    response = client.get(reverse("api_search"), {"q": "گوشی با کیفیت"})
    payload = response.json()
    assert payload["sort"] == "rating"
    assert [row["id"] for row in payload["results"]] == [middle.pk, costly.pk, cheap.pk]
    assert payload["results"][0]["average_rating"] == 4.5
    assert payload["results"][0]["rating_count"] == 2
    assert payload["results"][2]["average_rating"] is None


def test_sort_and_budget_are_extracted_from_one_model_response(market):
    _, middle, cheap = market
    query = "گوشی جیب پسند تا 25 میلیون"
    value = model_controls(
        "price_asc",
        "جیب پسند",
        {
            "phrase": "تا 25 میلیون",
            "lower": None,
            "upper": {"number": "25", "scale": 1_000_000, "currency": "toman", "inclusive": True},
        },
    )
    with patch(
        "catalog.services.query_intent._search_inference",
        side_effect=validated_controls(value),
    ) as model:
        result = search_products(query)
    model.assert_called_once()
    assert result.effective_sort == "price_asc"
    assert result.search_filters["max_price"] == 25_000_000
    assert list(result) == [cheap, middle]


def test_complete_model_intent_applies_typed_filters_and_budget_once(market):
    costly, middle, cheap = market
    for product in market:
        product.attributes = {
            "storage_gb": 512 if product == cheap else 256,
            "ram_gb": 8,
        }
        product.save(update_fields=["attributes"])
        product.variants.update(attributes=product.attributes)
        Offer.objects.filter(variant__product=product).update(color="بنفش")
    query = "گوشیی example بنفش 256 گیگ رم 8 گیگ تا 25 میلیون ارزون"
    value = {
        **model_controls(
            "price_asc",
            "ارزون",
            {
                "phrase": "تا 25 میلیون",
                "lower": None,
                "upper": {
                    "number": "25",
                    "scale": 1_000_000,
                    "currency": "toman",
                    "inclusive": True,
                },
            },
        ),
        "filters": [
            {"field": "category", "value": "phone", "phrase": "گوشیی"},
            {"field": "brand", "value": "example", "phrase": "example"},
            {"field": "color", "value": "بنفش", "phrase": "بنفش"},
            {"field": "storage_gb", "value": 256, "phrase": "256 گیگ"},
            {"field": "ram_gb", "value": 8, "phrase": "رم 8 گیگ"},
        ],
        "product_terms": "گوشیی example",
        "model_phrase": "",
        "visual_description": "",
        "purpose": "",
        "preference_ids": [],
        "correction": None,
    }
    with patch(
        "catalog.services.query_intent._search_inference",
        side_effect=validated_controls(value),
    ) as model:
        result = search_products(query)
    model.assert_called_once()
    assert list(result) == [middle]
    assert result.search_filters == {
        "category": "phone",
        "brand": "example",
        "color": "بنفش",
        "storage_gb": 256,
        "ram_gb": 8,
        "max_price": 25_000_000,
        "sort": "price_asc",
    }


def test_unified_intent_rejects_hallucinated_or_ambiguous_attributes():
    query = "iphone 17 pro max 256 گیگ آبی یا قرمز"
    value = {
        **model_controls(),
        "filters": [
            {"field": "storage_gb", "value": 512, "phrase": "256 گیگ"},
            {"field": "brand", "value": "samsung", "phrase": "iphone"},
            {"field": "ram_gb", "value": 17, "phrase": "17"},
            {"field": "color", "value": "آبی", "phrase": "آبی"},
            {"field": "category", "value": "made-up", "phrase": "iphone"},
        ],
        "model_phrase": "iphone 17 pro max",
        "visual_description": "iphone 17 pro max 256 گیگ",
    }
    with patch(
        "catalog.services.query_intent._search_inference",
        side_effect=validated_controls(value),
    ):
        result = interpret_search_controls(query)
    assert result["filters"] == {}
    assert result["model_phrase"] == "iphone 17 pro max"
    assert result["visual_description"] == ""


def test_model_storage_bound_is_strict_and_uses_recorded_variants(client, market):
    low, equal, high = market
    for product, size in zip(market, (128, 256, 512), strict=True):
        product.attributes = {"storage_gb": size}
        product.save(update_fields=["attributes"])
        product.variants.update(attributes=product.attributes)
    store = Store.objects.first()
    source = Source.objects.first()
    source_offers = []
    for size in (256, 512):
        page = RetailerProductPage.objects.create(
            source=source, external_id=f"range-{size}", url=f"https://shop.example/range-{size}"
        )
        variant = RetailerVariant.objects.create(
            page=page,
            category=high.category,
            external_id="one",
            title=f"گوشی Example {size}",
            model=f"Q{size}",
            brand="example",
            attributes={"storage_gb": size},
            identity_hash=f"range-{size}",
        )
        source_offers.append(
            Offer.objects.create(variant=variant, seller=store, price_toman=50_000_000)
        )
    query = "گوشی حافظه بیشتر 256 گیگ"
    value = {
        **model_controls(),
        "filters": [
            {"field": "category", "value": "phone", "operator": "eq", "phrase": "گوشی"},
            {
                "field": "storage_gb",
                "value": 256,
                "operator": "gt",
                "phrase": "حافظه بیشتر 256 گیگ",
            },
        ],
    }
    with patch(
        "catalog.services.query_intent._search_inference",
        side_effect=validated_controls(value),
    ):
        result = search_products(query)
        response = client.get(reverse("search"), {"q": query})
    assert list(result) == [high]
    assert [o.pk for o in result.source_offers] == [source_offers[1].pk]
    assert result.search_filters["storage_gb_gt"] == 256
    assert "storage_gb" not in result.search_filters
    assert any(chip["key"] == "storage_gb_gt" for chip in response.context["query_filter_chips"])
    manual = search_products("گوشی", storage_gb_gte=256)
    assert set(manual) == {equal, high}


def test_qwen_observed_typo_output_preserves_exact_model_and_capacity(market):
    wanted, other_edition, other_capacity = market
    for product, model, storage in (
        (wanted, "iphone 17 pro max", 256),
        (other_edition, "iphone 17 pro", 256),
        (other_capacity, "iphone 17 pro max", 512),
    ):
        product.title = model
        product.model = model
        product.brand = "apple"
        product.attributes = {"storage_gb": storage}
        product.save()
        product.variants.update(
            title=model, model=model, brand="apple", attributes=product.attributes
        )
    # The real Qwen output included a corrected model phrase rather than a
    # verbatim one. Only the grounded capacity and bounded correction survive.
    value = {
        **model_controls(),
        "filters": [
            {"field": "brand", "value": "apple", "operator": "eq", "phrase": "ایفن"},
            {"field": "category", "value": "phone", "operator": "eq", "phrase": ""},
            {"field": "storage_gb", "value": 256, "operator": "eq", "phrase": "256 گیگ"},
        ],
        "product_terms": "ایفن 17 pro max 256 گیگ",
        "model_phrase": "iphone 17 pro max",
        "correction": {"original": "ایفن", "replacement": "آیفون"},
    }
    with patch(
        "catalog.services.query_intent._search_inference",
        side_effect=validated_controls(value),
    ):
        result = search_products("ایفن 17 پرو مکس 256 گیگ")
    assert list(result) == [wanted]


def test_rating_requires_login_and_updates_one_vote(client, market, django_user_model):
    url = reverse("rate_product", args=[market[0].pk])
    assert client.post(url, {"score": 5}).status_code == 302
    assert not ProductRating.objects.exists()
    user = django_user_model.objects.create_user(username="rater")
    client.force_login(user)
    assert client.post(url, {"score": 9}).status_code == 400
    assert client.post(url, {"score": 5}).status_code == 302
    assert client.post(url, {"score": 2}).status_code == 302
    assert ProductRating.objects.count() == 1
    rating = ProductRating.objects.get()
    assert rating.score == 2 and rating.user == user
    detail = client.get(reverse("product", args=[market[0].pk]))
    assert detail.status_code == 200
    assert (
        BeautifulSoup(detail.content, "html.parser").select_one("#product-score option[selected]")[
            "value"
        ]
        == "2"
    )
