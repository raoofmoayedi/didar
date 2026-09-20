"""Public HTTP boundaries, using an isolated database and no external requests."""

import pytest
from django.urls import reverse

from catalog.models import (
    BaseProduct,
    Category,
    InteractionEvent,
    Offer,
    ProductPage,
    Report,
    Source,
    SourceVariant,
    Store,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def public_market():
    category = Category.objects.create(slug="phone", name="موبایل")
    store = Store.objects.create(name="فروشگاه", slug="route-store")
    source = Source.objects.create(
        store=store, key="route-source", base_url="https://store.example/", adapter="import"
    )
    product = BaseProduct.objects.create(
        category=category,
        title="گوشی NOVA P1",
        brand="NOVA",
        model="P1",
        attributes={"storage_gb": 128, "ram_gb": 8},
        identity_key="route-product",
    )
    page = ProductPage.objects.create(
        source=source, external_id="p1", url="https://store.example/p1"
    )
    variant = SourceVariant.objects.create(
        page=page,
        external_id="v1",
        category=category,
        title=product.title,
        attributes=product.attributes,
        identity_hash=product.identity_key,
        product=product,
        status="matched",
    )
    offer = Offer.objects.create(
        variant=variant, seller=store, price_toman=20_000_000, registration="registered"
    )
    return {"product": product, "offer": offer, "source": source, "store": store}


@pytest.mark.parametrize("route", ["product", "offer", "api_product", "api_history"])
@pytest.mark.parametrize("identifier", [0, 9223372036854775808, int("9" * 200)])
def test_missing_and_out_of_range_identifiers_return_404(client, route, identifier):
    response = client.get(reverse(route, args=[identifier]))
    assert response.status_code == 404
    if route.startswith("api_"):
        assert response.json() == {"error": "product_not_found"}


@pytest.mark.parametrize("route", ["search", "api_search"])
@pytest.mark.parametrize(
    "params",
    [
        {"min_price": "-1"},
        {"min_price": "1.5"},
        {"max_price": "Infinity"},
        {"min_price": "9" * 5000},
        {"ram_gb": "9" * 200},
        {"storage_gb": "-1"},
        {"screen_inches": "NaN"},
        {"screen_inches": "1e999"},
        {"q": "a" * 201},
        {"q": "hello\x00world"},
        {"category": "missing"},
        {"sort": "invalid"},
        {"mode": "invalid"},
        {"min_price": "20", "max_price": "10"},
    ],
)
def test_invalid_search_filters_return_validation_errors(client, public_market, route, params):
    response = client.get(reverse(route), params)
    assert response.status_code == 400
    if route == "api_search":
        assert response.json()["error"] == "invalid_filters"
        assert response.json()["details"]


@pytest.mark.parametrize("page", ["-1", "0", "1.5", "NaN", "9" * 5000, "۲"])
def test_invalid_pagination_uses_a_valid_page(client, public_market, page):
    for route, args in [("search", []), ("api_search", []), ("store", ["route-store"])]:
        response = client.get(reverse(route, args=args), {"page": page})
        assert response.status_code == 200
        if route == "api_search":
            assert response.json()["page"] == 1


@pytest.mark.parametrize("identifier", ["0", "-1", "1.5", "NaN", "9" * 200, "9" * 5000])
def test_invalid_report_target_is_rejected_without_writing(client, identifier):
    for field in ("product", "store"):
        response = client.post(
            reverse("report"),
            {field: identifier, "kind": "wrong_price", "message": "قیمت درست نیست"},
        )
        assert response.status_code == 400
    assert not Report.objects.exists()


@pytest.mark.parametrize("ids", ["1,2,3,4,5", "1,۲", "1,1.5", "1,", "1," + "9" * 5000])
def test_invalid_comparison_identifiers_are_rejected(client, ids):
    assert client.get(reverse("compare"), {"ids": ids}).status_code == 400


@pytest.mark.parametrize("route", ["offer", "visit_offer"])
def test_disabled_source_offer_is_unavailable_without_recording_click(client, public_market, route):
    source = public_market["source"]
    source.enabled = False
    source.save(update_fields=["enabled"])
    request = client.post if route == "visit_offer" else client.get
    response = request(reverse(route, args=[public_market["offer"].pk]))
    assert response.status_code == 404
    assert not InteractionEvent.objects.exists()


@pytest.mark.parametrize("route", ["offer", "visit_offer"])
def test_inactive_source_store_cannot_expose_an_active_sellers_offer(client, public_market, route):
    offer = public_market["offer"]
    offer.seller = Store.objects.create(name="فروشنده مستقل", slug="independent-seller")
    offer.save(update_fields=["seller"])
    source_store = public_market["store"]
    source_store.is_active = False
    source_store.save(update_fields=["is_active"])

    request = client.post if route == "visit_offer" else client.get
    response = request(reverse(route, args=[offer.pk]))
    assert response.status_code == 404
    assert not InteractionEvent.objects.exists()


@pytest.mark.parametrize("availability", ["in_stock", "out_of_stock"])
def test_catalog_and_api_hide_inactive_source_links_and_prices(client, public_market, availability):
    offer = public_market["offer"]
    offer.seller = Store.objects.create(name="فروشنده مستقل", slug="independent-seller")
    offer.availability = availability
    offer.save(update_fields=["seller", "availability"])
    source_store = public_market["store"]
    source_store.is_active = False
    source_store.save(update_fields=["is_active"])

    category_response = client.get(reverse("category", args=["phone"]))
    assert category_response.status_code == 200
    product = list(category_response.context["page_obj"])[0]
    assert product.min_price is None
    assert product.store_count == 0
    assert product.catalog_sellers == []
    assert product.source_links == []
    assert product.price_source is None
    assert "https://store.example/p1" not in category_response.content.decode()
    assert "ناموجود در فروشگاه‌های بررسی‌شده" not in category_response.content.decode()

    search_response = client.get(reverse("api_search"))
    assert search_response.status_code == 200
    assert search_response.json()["results"][0]["min_price"] is None
    assert search_response.json()["results"][0]["store_count"] == 0
    detail_response = client.get(reverse("api_product", args=[product.pk]))
    assert detail_response.status_code == 200
    assert detail_response.json()["min_price"] is None
    assert detail_response.json()["store_count"] == 0
    assert detail_response.json()["offers"] == []
