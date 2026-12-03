from datetime import timedelta
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from catalog.models import (
    CatalogProduct,
    Category,
    MatchDecision,
    Offer,
    RetailerProductPage,
    RetailerVariant,
    Source,
    Store,
)
from catalog.services.search import search_products

pytestmark = pytest.mark.django_db


@pytest.fixture
def make_offer(settings):
    settings.CATALOG_DEMO_ENABLED = False
    category = Category.objects.create(slug="phone", name="موبایل")
    store = Store.objects.create(slug="search-shop", name="فروشگاه جست‌وجو")
    source = Source.objects.create(store=store, key="search-shop", base_url="https://shop.example")

    def create(title="گوشی آیفون 13 باظرفیت 128", model="", **offer_values):
        number = RetailerProductPage.objects.count() + 1
        page = RetailerProductPage.objects.create(
            source=source,
            external_id=str(number),
            url=f"https://shop.example/product/{number}",
        )
        variant = RetailerVariant.objects.create(
            page=page,
            external_id="one",
            category=category,
            title=title,
            model=model,
            brand="",
            attributes={},
            identity_hash=f"search-{number}",
            status="review",
        )
        return Offer.objects.create(
            variant=variant,
            seller=store,
            **{"price_toman": 100_000_000, "registration": "unknown", **offer_values},
        )

    return create


@pytest.mark.parametrize("query", ["iphone 13", "iPhone13", "آیفون ۱۳", "اپل آیفون 13"])
def test_unlinked_merchant_offer_is_searchable_without_creating_product(make_offer, query):
    offer = make_offer()
    before_seen = offer.last_seen_at
    results = search_products(query)
    assert results == []
    assert [o.pk for o in results.source_offers] == [offer.pk]
    offer.refresh_from_db()
    assert offer.variant.product_id is None
    assert offer.variant.status == "review"
    assert offer.last_seen_at == before_seen
    assert not CatalogProduct.objects.exists()
    assert not MatchDecision.objects.exists()


def test_exact_model_search_only_hydrates_matching_offers(make_offer, settings):
    settings.CATALOG_CLOTHING_ENABLED = False
    wanted = make_offer(model="iphone 13")
    for number in range(8):
        make_offer(title=f"Samsung Galaxy A{number}", model=f"galaxy a{number}")
    with patch.object(Offer, "from_db", wraps=Offer.from_db) as hydrate:
        results = search_products("iphone 13")
    assert [offer.pk for offer in results.source_offers] == [wanted.pk]
    assert hydrate.call_count == 1


@pytest.mark.parametrize(
    "title,model",
    [
        ("گوشی iPhone 13 Pro", ""),
        ("گوشی آیفون ۱۳ پرو مکس", ""),
        ("گوشی iPhone 130", ""),
        ("گوشی iPhone 12", "iphone 12"),
        ("قاب گوشی iphone 13", "iphone 13"),
        ("محافظ صفحه آیفون ۱۳", ""),
        ("گوشی iPhone 13 / iPhone 14", ""),
        ("گوشی iPhone 13 14", ""),
    ],
)
def test_other_generations_editions_and_accessories_are_not_source_hits(make_offer, title, model):
    make_offer(title, model)
    assert search_products("iphone 13").source_offers == []


def test_noisy_merchant_model_keeps_explicit_capacity_suffix(make_offer):
    offer = make_offer("گوشی اپل مدل iPhone 13 256 CH", "iphone 13 256 ch")
    assert [o.pk for o in search_products("iphone 13").source_offers] == [offer.pk]
    assert search_products("iphone 13 pro").source_offers == []


@pytest.mark.parametrize(
    "hidden", ["old_revision", "disabled_source", "inactive_store", "demo", "no_price", "future"]
)
def test_source_search_respects_public_visibility(make_offer, hidden):
    offer = make_offer()
    variant = offer.variant
    if hidden == "old_revision":
        variant.is_current = False
        variant.save()
    elif hidden == "disabled_source":
        source = variant.page.source
        source.enabled = False
        source.save()
    elif hidden in {"inactive_store", "demo"}:
        store = offer.seller
        if hidden == "demo":
            store.is_demo = True
        else:
            store.is_active = False
        store.save()
    else:
        if hidden == "no_price":
            offer.price_toman = None
        else:
            offer.last_seen_at = timezone.now() + timedelta(days=1)
        offer.save()
    assert search_products("iphone 13").source_offers == []


def test_price_and_spec_filters_apply_without_guessing_unknown_values(make_offer):
    offer = make_offer()
    assert search_products("iphone 13", max_price=99_000_000).source_offers == []
    assert search_products("iphone 13 زیر ۹۹ میلیون").source_offers == []
    assert search_products("iphone 13", category="audio").source_offers == []
    assert search_products("iphone 13", storage_gb=128).source_offers == []
    assert search_products("iphone 13", brand="samsung").source_offers == []
    variant = offer.variant
    variant.attributes = {"storage_gb": 128}
    variant.save()
    assert [o.pk for o in search_products("iphone 13 128GB").source_offers] == [offer.pk]
    assert search_products("iphone 13 256GB").source_offers == []


def test_disputed_network_is_not_an_exact_source_match(make_offer):
    offer = make_offer("گوشی Galaxy A17 5G Galaxy A17 4G", "galaxy a17 4g")
    variant = offer.variant
    variant.attributes = {"identity_conflicts": ["network"]}
    variant.save()
    assert [o.pk for o in search_products("galaxy a17").source_offers] == [offer.pk]
    assert search_products("galaxy a17 4g").source_offers == []
    assert search_products("galaxy a17 5g").source_offers == []


def test_monitor_listings_do_not_expose_internal_matching_labels(make_offer, client, settings):
    settings.SEARCH_LLM_ENABLED = False
    monitor = Category.objects.create(slug="monitor", name="مانیتور")
    offer = make_offer("مانیتور Dell U2723QE", model="u2723qe")
    offer.variant.category = monitor
    offer.variant.save(update_fields=["category"])
    for response in (
        client.get(reverse("category", args=["monitor"])),
        client.get(reverse("search"), {"q": "مانیتور"}),
        client.get(reverse("offer", args=[offer.pk])),
    ):
        assert response.status_code == 200
        html = response.content.decode()
        assert offer.variant.title in html
        assert "پیشنهادهای فروشگاه‌ها" not in html
        assert "تطبیق مشخصات بررسی نشده" not in html


def test_source_cards_replace_empty_state_and_link_to_existing_offer_detail(make_offer, client):
    offer = make_offer(last_seen_at=timezone.now() - timedelta(days=7), availability="out_of_stock")
    response = client.get(reverse("search"), {"q": "iphone 13"})
    assert response.status_code == 200
    assert response.context["total_result_count"] == 1
    html = response.content.decode()
    assert "مدل دقیق پیدا نشد" not in html
    assert offer.variant.title in html
    assert "۱۰۰,۰۰۰,۰۰۰" in html
    assert "قیمت قدیمی" in html
    assert "ناموجود" not in html
    assert "از ۱ فروشنده" in html
    assert "تطبیق مشخصات بررسی نشده" not in html
    assert "پیشنهادهای فروشگاه‌ها" not in html
    assert reverse("offer", args=[offer.pk]) in html
    detail = client.get(reverse("offer", args=[offer.pk]))
    assert detail.context["source_url"] == offer.variant.page.url
    assert reverse("visit_offer", args=[offer.pk]) in detail.content.decode()
    assert 'class="compare-checkbox"' not in html
    payload = client.get(reverse("api_search"), {"q": "iphone 13"}).json()
    assert payload["total_count"] == payload["source_offer_count"] == 1
    assert payload["source_offers"][0]["id"] == offer.pk
    assert payload["source_offers"][0]["match_confirmed"] is False
    assert payload["source_offers"][0]["default_comparison_eligible"] is False


def test_source_offer_pagination_and_price_sort(make_offer, client):
    for number in range(14):
        make_offer(price_toman=100_000_000 + number)
    payload = client.get(
        reverse("api_search"),
        {
            "q": "iphone 13",
            "sort": "price_desc",
            "offer_page": 2,
        },
    ).json()
    assert payload["source_offer_count"] == 14
    assert payload["source_offer_pages"] == 2
    assert [row["price"] for row in payload["source_offers"]] == [100_000_001, 100_000_000]


def test_linked_offers_are_not_duplicated_in_source_results(make_offer):
    offer = make_offer()
    variant = offer.variant
    variant.product = CatalogProduct.objects.create(
        category=variant.category,
        title="iPhone 13",
        model="iphone 13",
        brand="apple",
        identity_key="linked-search",
        attributes={},
    )
    variant.save()
    results = search_products("iphone 13")
    assert len(results) == 1
    assert results.source_offers == []


def test_public_price_cards_hide_unknown_type_but_preserve_installment_warning(make_offer, client):
    offer = make_offer(price_kind="unknown")
    category_url = reverse("category", args=["phone"])
    for url in (category_url, reverse("offer", args=[offer.pk])):
        response = client.get(url)
        assert response.status_code == 200
        assert "نوع قیمت" not in response.content.decode()
        assert "۱۰۰,۰۰۰,۰۰۰" in response.content.decode()
    offer.refresh_from_db()
    assert offer.price_kind == "unknown"

    variant = offer.variant
    product = CatalogProduct.objects.create(
        category=variant.category,
        title=variant.title,
        model=variant.model,
        brand="apple",
        identity_key="unknown-price-kind",
    )
    variant.product = product
    variant.status = "matched"
    variant.save(update_fields=["product", "status"])
    assert "نوع قیمت" not in client.get(category_url).content.decode()
    offer.price_kind = "installment"
    offer.save(update_fields=["price_kind"])
    assert "اقساطی" in client.get(category_url).content.decode()
