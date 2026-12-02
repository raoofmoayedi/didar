from unittest.mock import patch

import pytest
from bs4 import BeautifulSoup
from django.urls import reverse

from catalog.models import (
    BaseProduct,
    Category,
    InteractionEvent,
    Offer,
    ProductPage,
    ProductRating,
    Source,
    SourceVariant,
    Store,
)
from catalog.profiles import normalize_text
from catalog.services.search import search_products
from catalog.services.sort_intent import extract_sort


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("گوشی ارزان", ("گوشی", "price_asc")),
        ("گوشی گرون‌ترین", ("گوشی", "price_desc")),
        ("گوشی باکیفیت", ("گوشی", "rating")),
        ("لپ تاپ های ارزان", ("لپ تاپ", "price_asc")),
        ("air m5 با کیفیت", ("air m5", "rating")),
        ("گوشی گران‌تر از ۲۰ میلیون", ("گوشی گران تر از 20 میلیون", "")),
        ("گوشی ارزان نباشه", ("گوشی ارزان نباشه", "")),
        ("تلویزیون با کیفیت تصویر خوب", ("تلویزیون با کیفیت تصویر خوب", "")),
        ("رادیو ارزان", ("رادیو", "price_asc")),
    ],
)
def test_sort_phrase_preserves_product_identifiers(query, expected):
    with patch("catalog.services.query_intent.interpret_sort") as interpret:
        assert extract_sort(normalize_text(query)) == expected
        interpret.assert_not_called()


def test_optional_llm_sort_parses_literal_order_without_removing_product():
    query = "گوشی بر اساس نظر خریداران مرتب کن"

    def infer(value):
        def inference(payload, prompt, validate, schema, **kwargs):
            try:
                return validate(value)
            except ValueError:
                return {}

        return inference

    with patch(
        "catalog.services.query_intent._search_inference",
        side_effect=infer({"sort": "rating", "phrase": "بر اساس نظر خریداران مرتب کن"}),
    ):
        assert extract_sort(query, use_llm=True) == ("گوشی", "rating")
    with patch(
        "catalog.services.query_intent._search_inference",
        side_effect=infer({"sort": "rating", "phrase": query}),
    ):
        assert extract_sort(query, use_llm=True) == (query, "")


@pytest.fixture
def market(db, settings):
    settings.SEARCH_LLM_ENABLED = False
    settings.CATALOG_DEMO_ENABLED = False
    category = Category.objects.create(slug="phone", name="گوشی")
    store = Store.objects.create(slug="rating-shop", name="Shop")
    source = Source.objects.create(key="rating-shop", store=store, base_url="https://shop.example")
    products = []
    for i, price in enumerate((30_000_000, 20_000_000, 10_000_000)):
        product = BaseProduct.objects.create(
            category=category,
            title=f"گوشی Example P{i}",
            brand="example",
            model=f"p{i}",
            identity_key=f"sort-{i}",
        )
        page = ProductPage.objects.create(
            source=source, external_id=str(i), url=f"https://shop.example/{i}"
        )
        variant = SourceVariant.objects.create(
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
