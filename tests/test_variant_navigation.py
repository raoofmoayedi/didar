import pytest
from django.urls import reverse

from catalog.models import (
    BaseProduct,
    Category,
    Offer,
    ProductFamily,
    ProductPage,
    Source,
    SourceVariant,
    Store,
)
from catalog.profiles import identity_key


@pytest.fixture
def family_catalog(db):
    category = Category.objects.create(slug="phone", name="موبایل")
    family = ProductFamily.objects.create(
        category=category, title="Galaxy A17", brand="samsung", model="a17", key="test-family"
    )
    store = Store.objects.create(slug="phone-store", name="فروشگاه آزمایشی")
    source = Source.objects.create(key="phone-source", store=store, base_url="https://shop.example")

    def add(
        capacity, ram, price, registration="registered", color="مشکی", *, product=None, page=None
    ):
        attrs = {"storage_gb": capacity, "ram_gb": ram, "package": "standard"}
        if product is None:
            product = BaseProduct.objects.create(
                category=category,
                family=family,
                title=f"Galaxy A17 {capacity}/{ram}",
                brand="samsung",
                model="a17",
                attributes=attrs,
                identity_key=identity_key("phone", "samsung", "a17", attrs),
            )
        if page is None:
            page = ProductPage.objects.create(
                source=source, external_id=str(product.pk), url=f"https://shop.example/{product.pk}"
            )
        variant = SourceVariant.objects.create(
            page=page,
            external_id=f"{capacity}-{ram}-{registration}-{color}",
            category=category,
            title=product.title,
            brand=product.brand,
            model=product.model,
            attributes=attrs,
            identity_hash=product.identity_key,
            product=product,
        )
        offer = Offer.objects.create(
            variant=variant, seller=store, color=color, registration=registration, price_toman=price
        )
        return product, offer

    first, first_offer = add(128, 4, 60_000_000)
    second, second_offer = add(128, 6, 72_000_000)
    add(128, 6, 45_000_000, "unregistered", product=second, page=second_offer.variant.page)
    add(128, 6, 55_000_000, color="آبی", product=second, page=second_offer.variant.page)
    return first, second, first_offer, second_offer


def test_family_links_keep_selected_technical_variant_and_offer_filters(client, family_catalog):
    first, second, first_offer, second_offer = family_catalog
    response = client.get(
        reverse("product", args=[first.pk]), {"color": "مشکی", "registration": "registered"}
    )
    assert response.status_code == 200
    options = response.context["family_variants"]
    assert [o["id"] for o in options] == [first.pk, second.pk]
    assert options[0]["selected"] and not options[1]["selected"]
    assert options[0]["price"] == first_offer.price_toman
    assert options[1]["price"] == second_offer.price_toman
    assert "رم 6 گیگابایت" in options[1]["label"]
    destination = client.get(options[1]["url"])
    assert destination.context["product"].pk == second.pk
    assert destination.context["summary"]["min_price"] == second_offer.price_toman
    api = client.get(
        reverse("api_product", args=[first.pk]), {"registration": "registered", "color": "مشکی"}
    ).json()
    assert api["variants"] == options


def test_without_confirmed_family_same_brand_is_only_a_related_product(client, family_catalog):
    first, second, _, _ = family_catalog
    second.family = None
    second.save(update_fields=["family"])
    assert client.get(reverse("product", args=[second.pk])).context["family_variants"] == []


def test_no_registered_price_for_selected_color_is_not_replaced_by_unregistered_offer(
    client, family_catalog
):
    first, second, _, second_offer = family_catalog
    second_offer.availability = "out_of_stock"
    second_offer.save(update_fields=["availability"])
    options = client.get(
        reverse("product", args=[first.pk]), {"color": "مشکی", "registration": "registered"}
    ).context["family_variants"]
    option = next(row for row in options if row["id"] == second.pk)
    assert option["price"] is None and option["stock_label"]


def test_digital_search_color_matches_same_offer(client, family_catalog):
    _, second, _, _ = family_catalog
    data = client.get(reverse("api_search"), {"category": "phone", "color": "آبی"}).json()
    assert [product["id"] for product in data["results"]] == [second.pk]
    assert data["results"][0]["display_price"] == 55_000_000


def test_offer_variant_navigation_uses_same_source_page_only(client, family_catalog):
    first, second, first_offer, second_offer = family_catalog
    source = second_offer.variant.page.source
    page = first_offer.variant.page
    variant = SourceVariant.objects.create(
        page=page,
        external_id="red",
        category=first.category,
        title=first.title,
        brand=first.brand,
        model=first.model,
        attributes=first.attributes,
        identity_hash=first.identity_key,
    )
    offer = Offer.objects.create(
        variant=variant,
        seller=source.store,
        color="قرمز",
        registration="unregistered",
        price_toman=42_000_000,
    )
    response = client.get(reverse("offer", args=[offer.pk]))
    options = response.context["family_variants"]
    assert {row["id"] for row in options} == {first_offer.pk, offer.pk}
    assert any(row["selected"] and row["price"] == 42_000_000 for row in options)

    first_offer.merchant_name = "Another marketplace vendor"
    first_offer.save(update_fields=["merchant_name"])
    assert client.get(reverse("offer", args=[offer.pk])).context["family_variants"] == []
