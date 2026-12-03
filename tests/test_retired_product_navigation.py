"""Old product links recover the originating offer without creating a match."""

import pytest
from django.urls import reverse

from catalog.comparison_identity import comparison_identity
from catalog.models import (
    CatalogProduct,
    Category,
    MatchLabel,
    Offer,
    RetailerProductPage,
    RetailerVariant,
    Source,
    Store,
)
from catalog.services.observed_pricing import observed_price_quotes, replacement_source_offer
from catalog.services.pricing import price_summary

pytestmark = pytest.mark.django_db


@pytest.fixture
def retired_product():
    category = Category.objects.create(slug="television", name="TV")
    store = Store.objects.create(slug="retired-tv-store", name="TV store")
    source = Source.objects.create(store=store, key="retired-tv", base_url="https://shop.example")
    page = RetailerProductPage.objects.create(
        source=source, external_id="123", url="https://shop.example/123"
    )
    attrs = {
        "screen_inches": 75,
        "panel": "lcd",
        "resolution": "3840x2160",
        "refresh_hz": 60,
        "identity_contract": "exact-v2",
    }
    identity = comparison_identity("television", "sony", "example-75", attrs)
    assert identity.eligible
    product = CatalogProduct.objects.create(
        category=category,
        title="Sony 75 TV",
        brand="sony",
        model="example-75",
        attributes={**attrs, "comparison_contract": identity.contract},
        identity_key=identity.key,
    )
    shared = dict(
        page=page,
        external_id="sku",
        category=category,
        title=product.title,
        brand=product.brand,
        model=product.model,
    )
    old = RetailerVariant.objects.create(
        **shared,
        attributes=attrs,
        identity_hash="previous-tv",
        is_current=False,
        product=product,
        status="matched",
    )
    Offer.objects.create(
        variant=old, seller=store, price_toman=299400000, availability="discontinued"
    )
    new = RetailerVariant.objects.create(
        **shared,
        attributes={k: v for k, v in attrs.items() if k != "panel"},
        identity_hash="current-tv",
        revision=2,
        status="review",
    )
    offer = Offer.objects.create(
        variant=new, seller=store, price_toman=299400000, availability="in_stock"
    )
    return product, old, new, offer


def test_old_product_link_leads_to_actual_source_offer(client, retired_product):
    product, old, new, offer = retired_product
    assert observed_price_quotes([product])[product.pk] == []
    assert price_summary(product)["min_price"] is None
    assert replacement_source_offer(product).pk == offer.pk
    response = client.get(reverse("product", args=[product.pk]), follow=True)
    assert response.redirect_chain == [(reverse("offer", args=[offer.pk]), 302)]
    assert response.status_code == 200
    assert response.context["offer"].price_toman == 299400000
    assert response.context["offer"].seller.name == "TV store"
    new.refresh_from_db()
    assert new.product_id is None
    assert product.variants.count() == 1
    assert price_summary(product)["min_price"] is None


@pytest.mark.parametrize(
    "reason",
    [
        "attribute",
        "model",
        "sku",
        "seller",
        "rejected",
        "inactive",
        "unpriced",
        "other_assignment",
        "current_member",
    ],
)
def test_no_redirect_to_different_or_unavailable_identity(client, retired_product, reason):
    product, old, new, offer = retired_product
    if reason == "attribute":
        new.attributes = {**new.attributes, "screen_inches": 65}
        new.save(update_fields=["attributes"])
    elif reason == "model":
        new.model = "different-model"
        new.save(update_fields=["model"])
    elif reason == "sku":
        new.external_id = "different-sku"
        new.save(update_fields=["external_id"])
    elif reason == "seller":
        offer.seller = Store.objects.create(slug="different-seller", name="Different seller")
        offer.save(update_fields=["seller"])
    elif reason == "rejected":
        MatchLabel.objects.create(variant=new, product=product, label="different", is_active=True)
    elif reason == "inactive":
        source = new.page.source
        source.enabled = False
        source.save(update_fields=["enabled"])
    elif reason == "unpriced":
        offer.price_toman = None
        offer.save(update_fields=["price_toman"])
    elif reason == "other_assignment":
        other = CatalogProduct.objects.create(
            category=product.category,
            title="Other",
            brand=product.brand,
            model=product.model,
            identity_key="other-assignment",
        )
        RetailerVariant.objects.filter(pk=new.pk).update(revision=3)
        RetailerVariant.objects.create(
            page=old.page,
            external_id=old.external_id,
            category=old.category,
            title=old.title,
            brand=old.brand,
            model=old.model,
            identity_hash="intermediate",
            revision=2,
            is_current=False,
            product=other,
        )
    elif reason == "current_member":
        RetailerVariant.objects.create(
            page=old.page,
            external_id="other-current",
            category=old.category,
            title=old.title,
            brand=old.brand,
            model=old.model,
            attributes=old.attributes,
            identity_hash="other-current",
            product=product,
        )
    assert replacement_source_offer(product) is None
    assert client.get(reverse("product", args=[product.pk])).status_code == 200


def test_explicit_filter_is_not_silently_removed(client, retired_product):
    product, _, _, _ = retired_product
    response = client.get(reverse("product", args=[product.pk]), {"color": "red"})
    assert response.status_code == 200


def test_multiple_successor_offers_are_not_resolved_arbitrarily(client, retired_product):
    product, old, new, offer = retired_product
    previous = RetailerVariant.objects.create(
        page=old.page,
        external_id="another-sku",
        category=old.category,
        title=old.title,
        brand=old.brand,
        model=old.model,
        attributes=old.attributes,
        identity_hash="second-old",
        is_current=False,
        product=product,
    )
    Offer.objects.create(variant=previous, seller=offer.seller, price_toman=250000000)
    current = RetailerVariant.objects.create(
        page=old.page,
        external_id=previous.external_id,
        category=old.category,
        title=old.title,
        brand=old.brand,
        model=old.model,
        attributes=new.attributes,
        identity_hash="second-current",
        revision=2,
    )
    Offer.objects.create(variant=current, seller=offer.seller, price_toman=250000000)
    assert replacement_source_offer(product) is None
    assert client.get(reverse("product", args=[product.pk])).status_code == 200
