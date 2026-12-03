"""Clothing is searchable without treating unverified seller variants as matches."""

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
from catalog.profiles import (
    identity_conflicts,
    identity_key,
    missing_identity,
    normalize_attributes,
)
from catalog.services.search import parse_query, search_products


def test_clothing_identity_requires_an_exact_size_and_keeps_color_as_offer_property():
    attrs = {"garment_type": "تی‌شرت", "size": "L", "package": "standard"}
    normalized = normalize_attributes("clothing", attrs)
    assert normalized["garment_type"] == "تیشرت"
    assert normalized["size"] == "l"
    assert not missing_identity("clothing", "Example", "A21", attrs)
    assert "size" in missing_identity("clothing", "Example", "A21", {**attrs, "size": "unknown"})
    assert identity_conflicts("clothing", attrs, {**attrs, "size": "XL"}) == ["size"]
    assert identity_key("clothing", "Example", "A21", attrs) == identity_key(
        "clothing", "Example", "A21", {**attrs, "color": "blue"}
    )


@pytest.fixture
def clothing_offers(db):
    category = Category.objects.create(slug="clothing", name="پوشاک")
    store = Store.objects.create(slug="clothing-example", name="فروشگاه لباس")
    source = Source.objects.create(
        store=store, key="clothing-example", base_url="https://shop.example"
    )
    page = RetailerProductPage.objects.create(
        source=source, external_id="A21", url="https://shop.example/a21"
    )
    offers = {}
    for index, (size, color) in enumerate(
        [("L", "مشکی"), ("XL", "مشکی"), ("L", "قرمز"), (None, "مشکی")]
    ):
        variant = RetailerVariant.objects.create(
            page=page,
            external_id=str(index),
            category=category,
            title="تیشرت ساده",
            brand="Example",
            model="A21",
            attributes={
                "garment_type": "تیشرت",
                "gender": "مردانه",
                "material": "پنبه",
                **({"size": size} if size else {}),
            },
            identity_hash=f"clothing-example-{index}",
            status="review",
        )
        offers[(size, color)] = Offer.objects.create(
            variant=variant, seller=store, color=color, price_toman=850_000
        )
    return offers


def test_clothing_search_uses_observed_size_and_offer_color(clothing_offers):
    assert parse_query("تی‌شرت مردانه سایز L زیر ۱ میلیون")["category"] == "clothing"
    results = search_products("تی‌شرت مردانه سایز L مشکی")
    assert results == []
    assert [offer.pk for offer in results.source_offers] == [clothing_offers[("L", "مشکی")].pk]
    assert not CatalogProduct.objects.exists()


def test_clothing_category_and_exact_attribute_filters_are_available(client, clothing_offers):
    response = client.get(
        reverse("api_search"),
        {"category": "clothing", "size": "l", "color": "مشکی", "material": "پنبه"},
    )
    assert response.status_code == 200
    assert [row["id"] for row in response.json()["source_offers"]] == [
        clothing_offers[("L", "مشکی")].pk
    ]
    page = client.get(reverse("category", args=["clothing"]))
    assert page.status_code == 200
    assert "Example" in page.context["brand_options"]
    assert {field.name for field in page.context["technical_fields"]} >= {
        "size",
        "color",
        "garment_type",
        "gender",
        "material",
    }
