from unittest.mock import patch

import pytest
from django.urls import reverse

from catalog.models import CatalogProduct, Category
from catalog.services.search import search_products

pytestmark = pytest.mark.django_db


@pytest.fixture
def models():
    phone = Category.objects.create(slug="phone", name="موبایل")
    rows = {}
    for index, (model, brand) in enumerate(
        [
            ("iphone 11 a2223", "apple"),
            ("iphone 12 a2404", "apple"),
            ("iphone 13", "apple"),
            ("iphone 13 pro", "apple"),
            ("iphone 13 pro max", "apple"),
            ("iphone 130", "apple"),
            ("galaxy a57 5g", "samsung"),
            ("galaxy a56", "samsung"),
            ("galaxy buds 2", "samsung"),
            ("galaxy s24 fe", "samsung"),
            ("galaxy s24 ultra", "samsung"),
            ("galaxy s24", "samsung"),
            ("redmi note 13 pro", "xiaomi"),
            ("galaxy s24 plus", "samsung"),
            ("iphone 13 mini", "apple"),
            ("redmi note 13 pro plus", "xiaomi"),
        ]
    ):
        rows[model] = CatalogProduct.objects.create(
            title=model,
            model=model,
            brand=brand,
            category=phone,
            identity_key=f"exact-{index}",
            attributes={"storage_gb": 256, "ram_gb": 8},
        )
    return rows


@pytest.mark.parametrize(
    "query,expected",
    [
        ("iPhone 13", "iphone 13"),
        ("آیفون ۱۳", "iphone 13"),
        ("آیفون۱۳", "iphone 13"),
        ("گوشی اپل آیفون ۱۳", "iphone 13"),
        ("iPhone13Pro", "iphone 13 pro"),
        ("آیفون ۱۳ پرو مکس", "iphone 13 pro max"),
        ("iPhone 13 ProMax", "iphone 13 pro max"),
        ("iphone 12", "iphone 12 a2404"),
        ("Galaxy A57", "galaxy a57 5g"),
        ("A ۵۷", "galaxy a57 5g"),
        ("سامسونگ A-57", "galaxy a57 5g"),
        ("گلکسی A57 5G", "galaxy a57 5g"),
        ("S24", "galaxy s24"),
        ("S24 FE", "galaxy s24 fe"),
        ("S24 Ultra", "galaxy s24 ultra"),
        ("ردمی نوت ۱۳ پرو", "redmi note 13 pro"),
        ("S24+", "galaxy s24 plus"),
        ("iphone 12 A2404", "iphone 12 a2404"),
        ("Redmi Note 13 Pro+", "redmi note 13 pro plus"),
    ],
)
@pytest.mark.parametrize("mode", ["hybrid", "lexical", "vector"])
def test_model_generation_suffix_and_aliases(models, query, expected, mode):
    results = search_products(query, mode=mode)
    assert results.model_query
    assert [p.pk for p in results] == [models[expected].pk]
    assert all(p.pk != models[expected].pk for p in results.alternatives)


def test_missing_model_is_not_replaced_by_similar_products(models):
    results = search_products("iPhone 14")
    assert results == []
    assert results.model_query
    assert results.alternatives
    assert results.alternatives[0].model.startswith("iphone 13")
    assert all(p.brand == "apple" for p in results.alternatives)
    assert len(results.alternatives) <= 6
    assert search_products("آیفون ۱۴").alternatives
    assert search_products("iphone 12 A9999") == []
    assert search_products("Galaxy A57 4G") == []


def test_alternatives_do_not_include_unrelated_galaxy_accessories(models):
    results = search_products("Galaxy A59")
    assert results == []
    assert {p.model for p in results.alternatives} == {"galaxy a57 5g", "galaxy a56"}


def test_filters_and_visibility_apply_to_exact_and_alternatives(models):
    assert search_products("iPhone 13", storage_gb=128).alternatives == []
    assert search_products("iPhone 13", max_price=1).alternatives == []
    assert search_products("iPhone 13", brand="samsung") == []
    assert search_products("iPhone 13 128GB") == []
    assert len(search_products("iPhone 13 256GB با ۸ گیگ رم")) == 1
    product = models["iphone 13"]
    product.is_active = False
    product.save(update_fields=["is_active"])
    assert search_products("iphone 13") == []


@pytest.mark.parametrize(
    "query",
    ["سامسونگ", "گوشی", "گوشی زیر ۳۰ میلیون", "گوشی با رم ۸ گیگ", "گوشی ۲۵۶ گیگ", "لپ تاپ ۱۵ اینچ"],
)
def test_broad_queries_are_not_model_queries(models, query):
    assert not search_products(query).model_query


def test_html_and_api_separate_suggestions_from_results(models, client):
    response = client.get(reverse("search"), {"q": "iPhone 14"})
    assert response.status_code == 200
    assert response.context["result_count"] == 0
    assert "مدل دقیق پیدا نشد" in response.content.decode()
    assert "مدل‌های نزدیک" in response.content.decode()
    payload = client.get(reverse("api_search"), {"q": "iPhone 14"}).json()
    assert payload["count"] == 0
    assert payload["results"] == []
    assert payload["model_query"] is True
    assert payload["alternatives"]


def test_api_prepares_exact_and_alternative_cards_in_one_batch(models, client):
    from web.views import decorate

    with patch("web.views.decorate", wraps=decorate) as prepare:
        payload = client.get(reverse("api_search"), {"q": "iphone 13"}).json()
    assert payload["results"] and payload["alternatives"]
    assert prepare.call_count == 1
    assert len(prepare.call_args.args[0]) == len(payload["results"]) + len(payload["alternatives"])


@pytest.mark.parametrize("sort", ["relevance", "price_asc", "price_desc", "newest", "popular"])
def test_sort_does_not_mix_models(models, sort):
    assert [p.model for p in search_products("iphone 13", sort=sort)] == ["iphone 13"]


def test_model_search_works_outside_phone_category(db):
    category = Category.objects.create(slug="laptop", name="لپ‌تاپ")
    product = CatalogProduct.objects.create(
        title="Dell XPS 13",
        model="XPS 13",
        brand="dell",
        category=category,
        identity_key="laptop-xps",
        attributes={},
    )
    assert [p.pk for p in search_products("Dell XPS 13")] == [product.pk]
    assert search_products("Dell XPS 14") == []


def test_pagination_counts_only_exact_models(models, client):
    original = models["iphone 13"]
    for index in range(13):
        CatalogProduct.objects.create(
            title=f"iPhone 13 capacity {index}",
            model="iphone 13",
            brand="apple",
            category=original.category,
            identity_key=f"paged-{index}",
            attributes={},
        )
    payload = client.get(reverse("api_search"), {"q": "iphone 13", "page": 2}).json()
    assert payload["count"] == 14
    assert payload["pages"] == 2
    assert len(payload["results"]) == 2
    assert all(row["model"] == "iphone 13" for row in payload["results"])
