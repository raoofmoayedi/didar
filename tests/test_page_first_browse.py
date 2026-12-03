from datetime import timedelta

import pytest
from django.utils import timezone

from catalog.models import (
    CatalogProduct,
    Category,
    Offer,
    RetailerProductPage,
    RetailerVariant,
    Source,
    Store,
)
from catalog.services import browse
from catalog.services.search import search_products
from catalog.services.source_search import search_source_offers

pytestmark = pytest.mark.django_db


@pytest.fixture
def browse_market(settings, monkeypatch):
    settings.CATALOG_CLOTHING_ENABLED = False
    settings.CATALOG_DEMO_ENABLED = True
    settings.CATALOG_PUBLIC_CACHE_SECONDS = 0
    now = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: now)
    category = Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(name="Browse shop", slug="browse-shop")
    source = Source.objects.create(store=store, key="browse-shop", base_url="https://shop.example")

    def add_offer(index, product=None, **fields):
        page = RetailerProductPage.objects.create(
            source=source, external_id=str(index), url=f"https://shop.example/{index}"
        )
        variant = RetailerVariant.objects.create(
            page=page,
            external_id=str(index),
            category=category,
            title=product.title if product else f"Listing {index:02}",
            brand="example",
            model=f"model {index}",
            attributes={"storage_gb": 128},
            identity_hash=f"variant-{index}",
            product=product,
        )
        return Offer.objects.create(
            variant=variant,
            seller=store,
            registration="registered",
            **fields,
        )

    for index in range(39):
        product = CatalogProduct.objects.create(
            category=category,
            title=f"Product {38 - index:02}",
            brand="example",
            model=f"model {index}",
            attributes={"storage_gb": 128},
            identity_key=f"product-{index}",
            is_demo=index % 13 == 0,
            is_active=index != 38,
        )
        if index % 5:
            add_offer(
                index,
                product,
                price_toman=1000 + index,
                availability="out_of_stock" if index % 7 == 0 else "in_stock",
                last_seen_at=now - timedelta(days=5 if index % 3 == 0 else 0),
            )
    for index in range(100, 129):
        add_offer(
            index,
            price_toman=1000 + index % 7,
            availability="out_of_stock" if index % 2 else "in_stock",
            last_seen_at=now - timedelta(days=5 if index % 3 == 0 else 0),
        )
    return now


def test_browse_product_pages_match_full_search_including_unpriced_tail(browse_market):
    reference = search_products("", category="phone")
    assert len(reference) == 38
    for number in range(1, 5):
        page = browse.browse_product_page("phone", number, now=browse_market)
        expected = reference[(number - 1) * 12 : number * 12]
        assert page.paginator.count == len(reference)
        assert [(p.pk, p.display_price) for p in page] == [
            (p.pk, p.display_price) for p in expected
        ]
    assert browse.browse_product_page("phone", 999).number == 4


def test_first_browse_page_does_not_validate_entire_category(browse_market, monkeypatch):
    original = browse.attach_browse_prices
    checked = []

    def track(products, **kwargs):
        checked.extend(product.pk for product in products)
        return original(products, **kwargs)

    monkeypatch.setattr(browse, "attach_browse_prices", track)
    page = browse.browse_product_page("phone", 1, now=browse_market)
    assert len(page) == 12
    assert len(checked) == browse.BROWSE_BATCH_SIZE < page.paginator.count


def test_sql_source_pages_match_full_sort_order_and_independent_page_numbers(browse_market):
    reference = search_source_offers(category="phone")
    raw, display = browse.browse_source_pages("phone", 2, 3, now=browse_market)
    assert raw.paginator.count == display.paginator.count == len(reference) == 29
    assert [offer.pk for offer in raw] == [offer.pk for offer in reference[12:24]]
    assert [offer.pk for offer in display] == [offer.pk for offer in reference[24:36]]
    assert all(not offer.match_confirmed for offer in display)


def test_html_browse_counts_and_page_items_match_existing_search_api(client, browse_market):
    from bs4 import BeautifulSoup

    expected = search_products("", category="phone")
    expected_items = [*expected, *expected.source_offers]
    # Every result belongs to exactly one page, including the boundary at
    # which canonical products end and unmatched offers begin.
    actual = []
    for number in range(1, 7):
        page = client.get("/category/phone/", {"page": number})
        assert page.status_code == 200
        assert page.context["result_count"] == len(expected)
        assert page.context["total_result_count"] == len(expected_items)
        assert page.context["source_display_count"] == len(expected.source_offers)
        assert page.context["catalog_page"].paginator.count == len(expected_items)
        assert list(page.context["catalog_page"]) == expected_items[(number - 1) * 12:number * 12]
        actual.extend(page.context["catalog_page"])
        html = BeautifulSoup(page.content, "html.parser")
        assert len(html.select(".search-grid")) == 1
        assert len(html.select("nav.pagination")) == 1
        assert "\u0635\u0641\u062d\u0647" in html.select_one("nav.pagination").get_text()
        assert "\u0646\u0645\u0627\u06cc\u0634" in html.select_one(".results-bar").get_text()
        assert len(html.select(".search-grid article.product-card")) == len(page.context["catalog_page"])
        assert not html.select("#source-results")
    assert actual == expected_items

    boundary = client.get("/category/phone/", {"page": 4})
    assert len(boundary.context["page_obj"]) == 2
    assert len(boundary.context["source_display_page"]) == 10
    legacy = client.get("/category/phone/", {"offer_page": 2})
    assert legacy.context["catalog_page"].number == (len(expected) + 12) // 12 + 1
    # Explicit page is the sole navigation state; the old parameter cannot
    # show another independent page beneath it.
    both = client.get("/category/phone/", {"page": 2, "offer_page": 2})
    assert list(both.context["catalog_page"]) == expected_items[12:24]


@pytest.mark.parametrize("sort", ["price_asc", "price_desc"])
def test_unified_search_sort_across_both_card_types(client, browse_market, sort):
    from bs4 import BeautifulSoup

    reference = search_products("", category="phone", sort=sort)
    expected = [*reference, *reference.source_offers]

    def amount(item):
        return item.display_price if isinstance(item, CatalogProduct) else item.price_toman

    direction = 1 if sort == "price_asc" else -1
    expected.sort(key=lambda item: (amount(item) is None, direction * (amount(item) or 0)))
    actual = []
    for number in range(1, 7):
        response = client.get("/search/", {"category": "phone", "sort": sort, "page": number})
        assert response.status_code == 200
        page = response.context["catalog_page"]
        actual.extend(page)
        assert page.paginator.count == len(expected)
        soup = BeautifulSoup(response.content, "html.parser")
        assert len(soup.select("nav.pagination")) == 1
        assert len(soup.select(".search-grid article.product-card")) == len(page)
    assert actual == expected


def test_text_search_skips_price_validation_for_rejected_products(browse_market, monkeypatch):
    from catalog.services import search

    target = CatalogProduct.objects.filter(is_active=True, is_demo=False).first()
    CatalogProduct.objects.filter(pk=target.pk).update(title="Searchmarker special")
    original = search.observed_price_quotes
    checked = []

    def track(products, **kwargs):
        checked.extend(product.pk for product in products)
        return original(products, **kwargs)

    monkeypatch.setattr(search, "observed_price_quotes", track)
    result = search.search_products(
        "searchmarker", category="phone", mode="lexical", include_source_offers=False
    )
    assert [product.pk for product in result] == checked == [target.pk]


def test_api_browse_paginates_without_full_catalog_ranking(client, browse_market, monkeypatch):
    from web import views

    reference = search_products("", category="phone")
    monkeypatch.setattr(
        views, "search_products",
        lambda *args, **kwargs: pytest.fail("Plain digital API browse ranked the entire catalog"),
    )
    payload = client.get("/api/search/", {
        "category": "phone", "page": 2, "offer_page": 2, "source_group_page": 3,
    }).json()
    assert payload["count"] == len(reference)
    assert payload["total_count"] == len(reference) + len(reference.source_offers)
    assert payload["source_offer_count"] == payload["source_group_count"] == len(reference.source_offers)
    assert [row["id"] for row in payload["results"]] == [p.pk for p in reference[12:24]]
    assert [row["id"] for row in payload["source_offers"]] == [
        o.pk for o in reference.source_offers[12:24]
    ]
    assert [row["representative"]["id"] for row in payload["source_groups"]] == [
        o.pk for o in reference.source_offers[24:36]
    ]

def test_ranking_uses_lean_linked_offers_without_changing_prices(browse_market):
    from catalog.services.observed_pricing import observed_price_quotes

    products = list(CatalogProduct.objects.filter(is_active=True).select_related("category")[:10])
    full = observed_price_quotes(products)
    lean = observed_price_quotes(products, ranking_only=True)
    assert any(lean.values())
    for pk in full:
        assert [(o.pk, o.price_toman, o.comparison_eligible) for o in lean[pk]] == [
            (o.pk, o.price_toman, o.comparison_eligible) for o in full[pk]
        ]
        for offer in lean[pk]:
            assert offer.variant.product_id == pk
            assert "page" not in offer.variant._state.fields_cache
            assert "product" in offer.variant._state.fields_cache


def test_brand_prefilter_keeps_all_normalized_aliases(client, browse_market):
    CatalogProduct.objects.filter(is_active=True).update(brand="other")
    products = list(CatalogProduct.objects.filter(is_active=True).order_by("pk")[:2])
    CatalogProduct.objects.filter(pk=products[0].pk).update(brand="Apple")
    CatalogProduct.objects.filter(pk=products[1].pk).update(brand="اپل")
    unlinked = list(RetailerVariant.objects.filter(product__isnull=True).order_by("pk")[:2])
    RetailerVariant.objects.filter(pk=unlinked[0].pk).update(brand="APPLE")
    RetailerVariant.objects.filter(pk=unlinked[1].pk).update(brand="اپل")
    result = search_products("", category="phone", brand="apple")
    assert {p.pk for p in result} == {p.pk for p in products}
    assert {o.variant_id for o in result.source_offers} == {v.pk for v in unlinked}
    payload = client.get("/api/search/", {"category": "phone", "brand": "apple"}).json()
    assert {p["id"] for p in payload["results"]} == {p.pk for p in products}
    assert all(o["source_url"] for o in payload["source_offers"])
