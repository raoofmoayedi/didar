from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from django.conf import settings
from django.urls import reverse
from django.utils import timezone

from catalog.models import (
    CatalogProduct,
    Category,
    Offer,
    ProductFamily,
    RetailerProductPage,
    RetailerVariant,
    Source,
    Store,
)
from catalog.profiles import identity_key, normalize_attributes


@pytest.fixture
def clothing_page(db):
    category = Category.objects.create(slug="clothing", name="پوشاک")
    store = Store.objects.create(name="Clothing store", slug="clothing-store")
    source = Source.objects.create(store=store, key="clothing-store", base_url="https://shop.test")
    return RetailerProductPage.objects.create(
        source=source, external_id="A1", title="Cotton t-shirt", url="https://shop.test/a1"
    ), category


def create_offer(page, category, key, size, color, price, *, seller=None, product=None, **kwargs):
    variant = RetailerVariant.objects.create(
        page=page,
        category=category,
        external_id=key,
        identity_hash=key,
        title=f"Cotton t-shirt {size}",
        brand="ShirtCo",
        model="A1",
        attributes={"garment_type": "تیشرت", "size": size, "package": "standard"},
        product=product,
    )
    return Offer.objects.create(
        variant=variant,
        seller=seller or page.source.store,
        price_toman=price,
        color=color,
        **kwargs,
    )


def test_grouping_is_after_filtering_and_raw_api_is_preserved(client, clothing_page):
    page, category = clothing_page
    current = create_offer(page, category, "l-black", "L", "black", 900)
    create_offer(page, category, "xl-black", "XL", "black", 700)
    create_offer(page, category, "l-red", "L", "red", 500)
    unavailable = create_offer(
        page, category, "l-blue", "L", "blue", 100, availability="out_of_stock"
    )
    stale = create_offer(
        page,
        category,
        "l-green",
        "L",
        "green",
        200,
        last_seen_at=timezone.now() - timedelta(hours=settings.PRICE_MAX_AGE_HOURS + 1),
    )
    query = {"category": "clothing", "size": "l"}
    payload = client.get(reverse("api_search"), query).json()
    assert payload["source_offer_count"] == 4
    assert {unavailable.pk, stale.pk} <= {v["id"] for v in payload["source_offers"]}
    assert payload["source_group_count"] == 1
    group = payload["source_groups"][0]
    assert group["min_price"] == 500
    assert group["max_price"] == 900
    assert group["sizes"] == ["L"]
    assert set(group["available_colors"]) == {"red", "black"}
    assert {(v["size"], v["color"]) for v in group["variants"]} == {
        ("L", "black"),
        ("L", "red"),
        ("L", "blue"),
        ("L", "green"),
    }

    query["max_price"] = 300
    payload = client.get(reverse("api_search"), query).json()
    assert payload["source_offers"] == []
    assert payload["source_group_count"] == 0
    query["max_price"] = 900
    query["color"] = "black"
    group = client.get(reverse("api_search"), query).json()["source_groups"][0]
    assert group["representative"]["id"] == current.pk
    assert group["min_price"] == 900
    assert parse_qs(urlsplit(group["url"]).query)["offer"] == [str(current.pk)]
    assert parse_qs(urlsplit(group["url"]).query)["size"] == ["l"]


def test_group_details_show_exact_observed_options_and_reject_other_listings(client, clothing_page):
    page, category = clothing_page
    available = create_offer(page, category, "l-black", "L", "black", 900)
    sold_out = create_offer(page, category, "xl-red", "XL", "red", 500, availability="out_of_stock")
    unpriced = create_offer(
        page, category, "m-blue", "M", "blue", None, availability="out_of_stock"
    )
    retired = create_offer(page, category, "s-white", "S", "white", 300)
    retired.variant.is_current = False
    retired.variant.save(update_fields=["is_current"])
    other_seller = Store.objects.create(name="Other seller", slug="other-seller")
    unrelated = create_offer(page, category, "m-white", "M", "white", 400, seller=other_seller)
    url = reverse("clothing_group", args=[page.pk, available.seller_id])
    response = client.get(url)
    assert response.status_code == 200
    assert response.context["selected_option"].offer.pk == available.pk
    assert response.context["selected_option"].price == 900
    assert response.context["selected_option"].can_visit
    assert {(v.size, v.color) for v in response.context["options"]} == {
        ("L", "black"),
        ("XL", "red"),
        ("M", "blue"),
    }
    for option in (sold_out, unpriced):
        response = client.get(url, {"offer": option.pk})
        assert response.status_code == 200
        assert response.context["selected_offer"].pk == option.pk
        assert response.context["selected_option"].price == option.price_toman
        assert response.context["selected_option"].availability == "out_of_stock"
        assert not response.context["selected_option"].can_visit
    for other in (retired, unrelated):
        assert client.get(url, {"offer": other.pk}).status_code == 404


def test_source_groups_keep_different_sellers_and_pages_separate_before_pagination(
    client, clothing_page
):
    page, category = clothing_page
    for number in range(15):
        create_offer(page, category, str(number), str(number), "black", 1_000)
    same_title = RetailerProductPage.objects.create(
        source=page.source, external_id="A2", title=page.title, url="https://shop.test/a2"
    )
    create_offer(same_title, category, "other-page", "L", "black", 2_000)
    other_seller = Store.objects.create(name="Other store", slug="other-store")
    create_offer(page, category, "other-seller", "L", "black", 3_000, seller=other_seller)
    api = client.get(reverse("api_search"), {"category": "clothing"}).json()
    assert api["source_offer_count"] == 17
    assert api["source_offer_pages"] == 2
    assert api["source_group_count"] == 3
    assert api["source_group_pages"] == 1
    assert sorted(g["offer_count"] for g in api["source_groups"]) == [1, 1, 15]
    response = client.get(reverse("category", args=["clothing"]))
    assert response.context["display_total_result_count"] == 3
    assert response.context["source_display_page"].paginator.count == 3
    assert not CatalogProduct.objects.exists()


def test_marketplace_merchants_do_not_share_clothing_variant_groups(client, clothing_page):
    page, category = clothing_page
    first = create_offer(page, category, "l", "L", "black", 900, merchant_name="Vendor A")
    second = create_offer(page, category, "xl", "XL", "black", 700, merchant_name="Vendor B")
    groups = client.get(reverse("api_search"), {"category": "clothing"}).json()["source_groups"]
    assert len(groups) == 2
    for group, expected in [(first, "Vendor A"), (second, "Vendor B")]:
        detail = client.get(
            reverse("clothing_group", args=[page.pk, group.seller_id]), {"offer": group.pk}
        )
        assert [o.offer.merchant_name for o in detail.context["options"]] == [expected]


def test_verified_clothing_family_display_keeps_different_identity_attributes_separate(
    client, clothing_page
):
    page, category = clothing_page
    family = ProductFamily.objects.create(
        category=category, title="ShirtCo A1", brand="ShirtCo", model="A1", key="shirtco-a1"
    )
    products = []
    for index, (size, material, price) in enumerate(
        [("L", "cotton", 900), ("XL", "cotton", 700), ("M", "polyester", 500), ("S", None, 400)]
    ):
        attrs = {"garment_type": "تیشرت", "size": size, "package": "standard"}
        if material:
            attrs["material"] = material
        product = CatalogProduct.objects.create(
            family=family,
            category=category,
            title=f"Cotton t-shirt {size}",
            brand="ShirtCo",
            model="A1",
            attributes=normalize_attributes("clothing", attrs),
            identity_key=identity_key("clothing", "ShirtCo", "A1", attrs),
        )
        create_offer(page, category, str(index), size, "black", price, product=product)
        products.append(product)

    response = client.get(reverse("category", args=["clothing"]))
    group_products = list(response.context["page_obj"])
    assert len(group_products) == 3
    grouped = next(p for p in group_products if getattr(p, "is_clothing_family", False))
    assert grouped.pk == products[1].pk
    assert set(grouped.clothing_family_sizes) == {"l", "xl"}
    assert grouped.display_price == 700
    assert set(p.pk for p in grouped.clothing_family_members) == {products[0].pk, products[1].pk}
    response = client.get(reverse("category", args=["clothing"]), {"size": "L"})
    assert [p.pk for p in response.context["page_obj"]] == [products[0].pk]
    assert client.get(reverse("api_search"), {"category": "clothing"}).json()["count"] == 4
    assert CatalogProduct.objects.count() == 4
