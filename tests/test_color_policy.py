from datetime import timedelta

import pytest
from django.conf import settings
from django.utils import timezone

from catalog.colors import color_matches, normalize_color
from catalog.exact_identity import strict_identity
from catalog.models import (
    CatalogProduct,
    Category,
    Offer,
    PriceRecord,
    RetailerProductPage,
    RetailerVariant,
    Source,
    Store,
)
from catalog.services.observed_pricing import observed_price_quotes
from catalog.services.pricing import price_history, price_summaries, price_summary
from catalog.services.search import parse_query, search_products


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("Blue", "ابی"),
        ("آبی", "آبي"),
        ("سیاه", "مشکی"),
        ("Black", "مشکی"),
        ("ّبژ", "beige"),
        ("ابی روشن", "آبی روشن"),
    ],
)
def test_equivalent_color_labels(left, right):
    assert color_matches(left, right)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("مشکی - آبی", "مشکی"),
        ("آبی یخی", "آبی"),
        ("سرمه ای", "آبی"),
        ("ارغوانی", "بنفش"),
        ("", ""),
        ("unknown", "نامشخص"),
        ("همه رنگ ها", "مشکی"),
        ("سفید صدفی", "white"),
    ],
)
def test_non_equivalent_colors_are_not_collapsed(left, right):
    assert not color_matches(left, right)
    if "همه رنگ ها" == left:
        assert not normalize_color(left)


def test_color_inference_is_explicit_and_does_not_guess_alternatives():
    assert parse_query("گوشی بنفش، زیر ۱۰۰ میلیون تومان") == {
        "category": "phone",
        "color": "بنفش",
        "max_price": 100_000_000,
    }
    assert parse_query("گوشی آبی یخی")["color"] == "آبی یخی"
    assert parse_query("آیفون 17 پرو مشکی")["color"] == "مشکی"
    assert parse_query("رنگ blue")["color"] == "آبی"
    for query in (
        "گوشی آبی یا مشکی",
        "گوشی مشکی و سفید",
        "گوشی مدل آبی",
        "گوشی بدون رنگ مشکی",
        "Black Shark 5",
        "مشکی",
    ):
        assert "color" not in parse_query(query)


@pytest.fixture
def make_offer(db):
    def make(
        category_slug,
        key,
        color,
        price,
        *,
        product=None,
        attributes=None,
        title=None,
        model="iphone 17",
        **terms,
    ):
        name = {"phone": "موبایل", "clothing": "پوشاک", "audio": "هدفون"}.get(
            category_slug, category_slug
        )
        category, _ = Category.objects.get_or_create(slug=category_slug, defaults={"name": name})
        store, _ = Store.objects.get_or_create(slug="color-test", defaults={"name": "Color test"})
        source, _ = Source.objects.get_or_create(
            key="color-test", defaults={"store": store, "base_url": "https://shop.example"}
        )
        page = RetailerProductPage.objects.create(
            source=source, external_id=key, title=title or model, url=f"https://shop.example/{key}"
        )
        attrs = product.attributes if product is not None else attributes or {}
        variant = RetailerVariant.objects.create(
            page=page,
            category=category,
            external_id=key,
            identity_hash=product.identity_key if product else key,
            title=title or model,
            brand=product.brand if product else "apple",
            model=product.model if product else model,
            attributes=attrs,
            product=product,
        )
        return Offer.objects.create(
            variant=variant,
            seller=store,
            color=color,
            price_toman=price,
            registration="registered" if category_slug == "phone" else "not_applicable",
            **terms,
        )

    return make


@pytest.mark.parametrize(
    "category",
    [
        "phone",
        "laptop",
        "tablet",
        "television",
        "monitor",
        "audio",
        "watch",
        "console",
        "camera",
        "network",
        "clothing",
    ],
)
def test_explicit_color_filter_works_for_every_category_without_rewriting_raw_label(
    make_offer, category, settings
):
    settings.CATALOG_WATCH_MIN_PRICE_TOMAN = 0  # Exercise color matching with synthetic prices.
    settings.CATALOG_CONSOLE_MIN_PRICE_TOMAN = 0
    settings.CATALOG_NETWORK_ENABLED = True
    settings.CATALOG_CAMERA_ENABLED = True
    first = make_offer(category, "first", "ابی", 100)
    second = make_offer(category, "second", "Blue", 120)
    make_offer(category, "shade", "آبی یخی", 90)
    make_offer(category, "unknown", "", 80)
    result = search_products(category=category, color="آبی")
    assert {offer.pk for offer in result.source_offers} == {first.pk, second.pk}
    first.refresh_from_db()
    assert first.color == "ابی"


def test_model_search_uses_offer_color_budget_and_fresh_stock_together(make_offer):
    make_offer("phone", "white", "سفید", 30_000_000)
    make_offer("phone", "black", "مشکی", 20_000_000)
    make_offer("phone", "expensive", "بنفش", 110_000_000)
    make_offer("phone", "sold", "purple", 50_000_000, availability="out_of_stock")
    make_offer(
        "phone",
        "stale",
        "بنفش",
        50_000_000,
        last_seen_at=timezone.now() - timedelta(hours=settings.PRICE_MAX_AGE_HOURS + 1),
    )
    make_offer("phone", "unknown-stock", "purple", 40_000_000, availability="unknown")
    make_offer("phone", "noncash", "purple", 10_000_000, price_kind="installment")
    query = "آیفون 17 بنفش، زیر 100 میلیون تومان"
    assert not search_products(query).source_offers
    correct = make_offer("phone", "current", "purple", 99_000_000)
    result = search_products(query)
    assert result.selected_color == "بنفش"
    assert [offer.pk for offer in result.source_offers] == [correct.pk]
    explicit = search_products(query, color="black")
    assert [offer.color for offer in explicit.source_offers] == ["مشکی"]


def test_color_query_filters_linked_product_and_preserves_price_scope(make_offer):
    category = Category.objects.create(slug="phone", name="موبایل")
    product = CatalogProduct.objects.create(
        category=category,
        brand="apple",
        model="iphone 17",
        title="Apple iPhone 17",
        identity_key="legacy-phone",
    )
    make_offer("phone", "white", "white", 20_000_000, product=product)
    make_offer("phone", "expensive", "purple", 110_000_000, product=product)
    make_offer("phone", "sold", "purple", 30_000_000, product=product, availability="out_of_stock")
    query = "آیفون 17 بنفش زیر 100 میلیون تومان"
    assert not search_products(query)
    correct = make_offer("phone", "current", "بنفش", 90_000_000, product=product)
    result = search_products(query)
    assert len(result) == 1 and result[0].pk == product.pk
    assert result[0].display_offer.pk == correct.pk
    assert result[0].display_price == correct.price_toman


def test_exact_clothing_color_inconsistency_never_supplies_canonical_price(make_offer):
    category = Category.objects.create(slug="clothing", name="پوشاک")
    attrs = {
        "garment_type": "tshirt",
        "size": "L",
        "size_system": "alpha",
        "colorway": "black",
        "article_number": "ART-3928",
        "pack_count": 1,
        "package": "standard",
    }
    identity = strict_identity("clothing", "example", "article 3928", attrs)
    assert identity.eligible
    product = CatalogProduct.objects.create(
        category=category,
        title="Black shirt",
        brand="example",
        model="article 3928",
        attributes=identity.attributes,
        identity_key=identity.key,
    )
    correct = make_offer("clothing", "correct", "مشکی", 200, product=product)
    wrong = make_offer("clothing", "wrong", "white", 50, product=product)
    unknown = make_offer("clothing", "unknown", "", 40, product=product)
    assert price_summary(product)["min_price"] == 200
    assert price_summary(product, color="white")["offer_count"] == 0
    assert price_summaries([product], color="black")[product.pk]["min_price"] == 200
    assert [row.pk for row in observed_price_quotes([product])[product.pk]] == [correct.pk]
    for offer, color in ((correct, "black"), (wrong, "white"), (unknown, "")):
        PriceRecord.objects.create(
            offer=offer,
            price_toman=offer.price_toman,
            availability="in_stock",
            event_key=f"color-history-{offer.pk}",
            conditions={"condition": "new", "price_kind": "cash", "color": color},
        )
    assert price_history(product)[0]["price"] == 200
    assert price_history(product, color="مشکی")[0]["price"] == 200
    assert not price_history(product, color="white")
