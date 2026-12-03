from datetime import timedelta

import pytest
from bs4 import BeautifulSoup
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from catalog.models import (
    CatalogProduct,
    Category,
    InteractionEvent,
    MatchDecision,
    Offer,
    PageSnapshot,
    PriceRecord,
    RetailerProductPage,
    RetailerVariant,
    ReviewTask,
    Source,
    Store,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def pending_offer(settings):
    settings.CATALOG_DEMO_ENABLED = False
    category = Category.objects.create(slug="phone", name="موبایل")
    store = Store.objects.create(name="فروشگاه واقعی", slug="observed-shop")
    source = Source.objects.create(
        store=store, key="observed-shop", base_url="https://store.example"
    )
    page = RetailerProductPage.objects.create(
        source=source, external_id="one", url="https://store.example/product/one", title="صفحهٔ گوشی"
    )
    variant = RetailerVariant.objects.create(
        page=page,
        external_id="one",
        category=category,
        title="گوشی ثبت‌شدهٔ فروشگاه",
        brand="Samsung",
        model="S24",
        attributes={"storage_gb": 256},
        identity_hash="observed-one",
        status="review",
    )
    ReviewTask.objects.create(variant=variant, reason="missing_identity")
    return Offer.objects.create(
        variant=variant,
        seller=store,
        price_toman=20_000_000,
        registration="unknown",
        last_seen_at=timezone.now() - timedelta(days=7),
    )


def test_unmatched_offer_price_is_visible_without_changing_review_or_match(
    client, pending_offer, settings
):
    settings.CSRF_COOKIE_SECURE = True
    before_seen = pending_offer.last_seen_at
    detail = client.get(reverse("offer", args=[pending_offer.pk]))
    assert detail.status_code == 200
    assert detail.context["product"] is None
    assert detail.context["offer"].match_confirmed is False
    assert detail.context["offer"].is_stale is True
    html = detail.content.decode()
    assert "۲۰,۰۰۰,۰۰۰" in html
    assert "تطبیق مشخصات بررسی نشده" not in html
    assert "نیازمند به‌روزرسانی" in html
    assert "مقایسه با دیگر فروشگاه‌ها" not in html
    assert pending_offer.variant.title in html
    assert "حافظه (گیگابایت)" in html
    assert pending_offer.variant.page.url in html
    page = BeautifulSoup(detail.content, "html.parser")
    assert page.select_one(".item-detail-main #offers .seller-offer-buy a")["href"] == (
        pending_offer.variant.page.url
    )
    assert page.select_one(".item-detail-side #history")
    assert page.select_one(".item-detail-side details.spec-disclosure")
    store = client.get(reverse("store", args=[pending_offer.seller.slug]))
    assert store.status_code == 200
    assert store.context["page_obj"].paginator.count == 1
    assert list(store.context["page_obj"]) == [pending_offer]
    assert "۲۰,۰۰۰,۰۰۰" in store.content.decode()
    listing = BeautifulSoup(store.content, "html.parser")
    title = listing.select_one("article.product-card h3 a")
    assert title.get_text(strip=True) == pending_offer.variant.title
    assert title["href"] == reverse("offer", args=[pending_offer.pk])
    assert len(listing.select(".product-grid")) == 1
    assert not listing.select(".observed-offer-table")
    pending_offer.refresh_from_db()
    pending_offer.variant.refresh_from_db()
    assert pending_offer.last_seen_at == before_seen
    assert pending_offer.variant.product_id is None and pending_offer.variant.status == "review"
    assert ReviewTask.objects.get().status == "pending"
    assert not MatchDecision.objects.exists()


def test_home_displays_pending_category_fallback_without_confirming_match(client, pending_offer):
    response = client.get(reverse("home"))
    assert response.status_code == 200
    html = response.content.decode()
    assert pending_offer.variant.title in html
    assert reverse("offer", args=[pending_offer.pk]) in html
    assert "آخرین قیمت‌های فروشگاه‌ها" not in html
    assert "تطبیق مشخصات بررسی نشده" not in html
    assert "۲۰,۰۰۰,۰۰۰" in html
    assert "product_count" not in response.context
    assert response.context["categories"][0].product_count == 0
    assert response.context["categories"][0].display_count == 1
    assert "observed_offers" not in response.context
    for url in (reverse("search"), reverse("category", args=["phone"])):
        response = client.get(url)
        assert response.status_code == 200
        html = response.content.decode()
        assert pending_offer.variant.title in html
        assert "۲۰,۰۰۰,۰۰۰" in html
        assert "تطبیق مشخصات بررسی نشده" not in html
        assert "پیشنهادهای فروشگاه‌ها" not in html
    assert not CatalogProduct.objects.exists()
    pending_offer.variant.refresh_from_db()
    assert pending_offer.variant.status == "review"


def test_brand_filter_uses_public_store_listings_in_each_category(client, pending_offer):
    phone = pending_offer.variant.category
    laptop = Category.objects.create(slug="laptop", name="لپ‌تاپ")
    for category, brand in ((phone, "سامسونگ"), (phone, "Xiaomi"), (phone, "other"), (laptop, "ASUS")):
        variant = RetailerVariant.objects.create(
            page=pending_offer.variant.page,
            external_id=brand,
            category=category,
            title=brand,
            brand=brand,
            identity_hash=brand,
        )
        Offer.objects.create(variant=variant, seller=pending_offer.seller, price_toman=1_000)

    for route, params, expected_brands in (
        (reverse("category", args=["phone"]), {}, ["", "Samsung", "Xiaomi"]),
        (reverse("search"), {"category": "laptop"}, ["", "ASUS"]),
        (reverse("search"), {"q": "گوشی"}, ["", "Samsung", "Xiaomi"]),
        (reverse("search"), {"q": "لپ تاپ"}, ["", "ASUS"]),
        (reverse("search"), {"q": "S24"}, ["", "Samsung", "Xiaomi"]),
        (reverse("search"), {}, ["", "ASUS", "Samsung", "Xiaomi"]),
    ):
        response = client.get(route, params)
        assert response.status_code == 200
        options = BeautifulSoup(response.content, "html.parser").select('input[name="brand"]')
        assert [option["value"] for option in options] == expected_brands

    response = client.get(reverse("category", args=["phone"]), {"brand": "سامسونگ"})
    assert {offer.variant.brand for offer in response.context["source_offer_page"]} == {
        "Samsung",
        "سامسونگ",
    }
    assert response.context["selected_brand"] == "Samsung"


def test_brand_facets_follow_every_digital_category_and_inferred_query(client, pending_offer, settings):
    settings.SEARCH_LLM_ENABLED = False
    categories = [
        ("phone", "گوشی", "Samsung"),
        ("television", "تلویزیون", "VisionBrand"),
        ("laptop", "لپ تاپ", "NotebookBrand"),
        ("tablet", "تبلت", "TabletBrand"),
        ("monitor", "مانیتور", "DisplayBrand"),
        ("audio", "هدفون", "AudioBrand"),
        ("watch", "ساعت هوشمند", "WatchBrand"),
        ("console", "کنسول بازی", "ConsoleBrand"),
    ]
    for slug, label, brand in categories[1:]:
        category = Category.objects.create(slug=slug, name=label)
        variant = RetailerVariant.objects.create(
            page=pending_offer.variant.page, external_id=slug, category=category,
            title=f"{label} {brand}", brand=brand, model=f"{brand} test",
            identity_hash=f"facets-{slug}",
        )
        Offer.objects.create(variant=variant, seller=pending_offer.seller, price_toman=30_000_000)
    for slug, label, brand in categories:
        for path, params in (
            (reverse("category", args=[slug]), {}),
            (reverse("search"), {"q": label}),
        ):
            response = client.get(path, params)
            assert response.status_code == 200
            assert response.context["brands"] == [brand], (slug, params)
            assert response.context["brand_options"] == [brand]
    response = client.get(reverse("search"), {"category": "phone", "brand": "NotebookBrand"})
    assert response.context["brands"] == ["Samsung"]
    assert response.context["selected_brand"] == "NotebookBrand"


def test_offer_shows_original_store_specifications(client, pending_offer):
    snapshot = PageSnapshot.objects.create(
        page=pending_offer.variant.page,
        content_hash="source-claims",
        raw_data={
            "_retailer_evidence": {
                "properties": [
                    {"label": "نوع باتری", "value": "لیتیوم-یون", "source": "dom"},
                    {"label": "نوع باتری", "value": "لیتیوم-یون", "source": "jsonld"},
                ]
            }
        },
    )
    PriceRecord.objects.create(
        offer=pending_offer,
        snapshot=snapshot,
        price_toman=pending_offer.price_toman,
        availability=pending_offer.availability,
        event_key="source-claims",
    )
    response = client.get(reverse("offer", args=[pending_offer.pk]))
    assert response.status_code == 200
    assert response.context["source_specs"] == [("نوع باتری", "لیتیوم-یون")]
    disclosure = BeautifulSoup(response.content, "html.parser").select_one(
        "details.spec-disclosure"
    )
    assert disclosure is not None and not disclosure.has_attr("open")
    assert disclosure.summary.get_text(strip=True) == "مشخصات فنی"
    assert "نوع باتری" in disclosure.get_text()


@pytest.mark.parametrize(
    "price_kind,label", [("cash", "نقدی"), ("installment", "اقساطی"), ("unknown", "نامشخص")]
)
def test_unavailable_and_noncash_observations_remain_labelled(
    client, pending_offer, price_kind, label
):
    pending_offer.price_kind = price_kind
    pending_offer.availability = "out_of_stock"
    pending_offer.save(update_fields=["price_kind", "availability"])
    response = client.get(reverse("offer", args=[pending_offer.pk]))
    assert response.status_code == 200
    text = response.content.decode()
    assert label in text and "ناموجود" in text and "۲۰,۰۰۰,۰۰۰" in text
    assert "آخرین مشاهده" in text


def test_unmatched_visit_keeps_safe_redirect_without_creating_product_interaction(
    client, pending_offer
):
    response = client.post(reverse("visit_offer", args=[pending_offer.pk]))
    assert response.status_code == 302 and response.url == pending_offer.variant.page.url
    assert not InteractionEvent.objects.exists()
    assert not CatalogProduct.objects.exists()
    assert pending_offer.variant.reviews.get().status == "pending"


def test_offer_chart_only_uses_comparable_cash_observations(client, pending_offer):
    terms = {
        "price_kind": "cash",
        "condition": pending_offer.condition,
        "registration": pending_offer.registration,
        "color": pending_offer.color,
    }
    now = timezone.now()
    for index, (day, price, availability, changes) in enumerate(
        (
            (3, 21_000_000, "in_stock", {}),
            (2, 20_000_000, "in_stock", {}),
            (2, 22_000_000, "in_stock", {}),
            (2, 1, "out_of_stock", {}),
            (2, 2, "in_stock", {"price_kind": "installment"}),
            (2, 3, "in_stock", {"registration": "unregistered"}),
            (2, 4, "in_stock", {"color": "black"}),
        )
    ):
        PriceRecord.objects.create(
            offer=pending_offer,
            price_toman=price,
            availability=availability,
            conditions={**terms, **changes},
            event_key=f"trend-{index}",
            observed_at=now - timedelta(days=day),
        )
    detail = client.get(reverse("offer", args=[pending_offer.pk]))
    assert [item["price"] for item in detail.context["history"]] == [21_000_000, 20_000_000]
    assert detail.context["chart"]["count"] == 2


def test_linked_visit_still_records_the_product_interaction(client, pending_offer):
    variant = pending_offer.variant
    product = CatalogProduct.objects.create(
        category=variant.category,
        title=variant.title,
        brand=variant.brand,
        model=variant.model,
        attributes=variant.attributes,
        identity_key="observed-product",
    )
    variant.product = product
    variant.save(update_fields=["product"])
    detail = client.get(reverse("offer", args=[pending_offer.pk]))
    assert detail.status_code == 200 and detail.context["offer"].match_confirmed
    assert reverse("product", args=[product.pk]) in detail.content.decode()
    assert client.post(reverse("visit_offer", args=[pending_offer.pk])).status_code == 302
    assert InteractionEvent.objects.get().product == product


@pytest.mark.parametrize(
    "invalid",
    [
        "javascript:alert(1)",
        "https://other.example/product/one",
        "http://store.example/product/one",
        "https://user:secret@store.example/product/one",
        "https://store.example\\@other.example/one",
    ],
)
def test_unmatched_offer_outbound_guard_rejects_unsafe_or_cross_origin(
    client, pending_offer, invalid
):
    page = pending_offer.variant.page
    page.url = invalid
    page.save(update_fields=["url"])
    assert client.post(reverse("visit_offer", args=[pending_offer.pk])).status_code == 404
    assert not InteractionEvent.objects.exists()
    detail = client.get(reverse("offer", args=[pending_offer.pk]))
    assert detail.status_code == 200
    assert detail.context["source_url"] == ""
    assert "رفتن به فروشگاه" not in detail.content.decode()


@pytest.mark.parametrize(
    "blocked",
    [
        "source_disabled",
        "source_store_inactive",
        "seller_inactive",
        "source_demo",
        "seller_demo",
        "retired",
        "future",
        "zero",
        "missing",
    ],
)
def test_raw_offer_visibility_retains_source_seller_and_observation_guards(
    client, pending_offer, blocked
):
    source = pending_offer.variant.page.source
    if blocked == "source_disabled":
        source.enabled = False
        source.save(update_fields=["enabled"])
    elif blocked in {"source_store_inactive", "source_demo"}:
        other = Store.objects.create(name="فروشنده دوم", slug="second-seller")
        pending_offer.seller = other
        pending_offer.save(update_fields=["seller"])
        store = source.store
        if blocked == "source_demo":
            store.is_demo = True
        else:
            store.is_active = False
        store.save()
    elif blocked in {"seller_inactive", "seller_demo"}:
        store = pending_offer.seller
        if blocked == "seller_demo":
            store.is_demo = True
        else:
            store.is_active = False
        store.save()
    elif blocked == "retired":
        pending_offer.variant.is_current = False
        pending_offer.variant.save(update_fields=["is_current"])
    else:
        if blocked == "future":
            pending_offer.last_seen_at = timezone.now() + timedelta(minutes=10)
        else:
            pending_offer.price_toman = 0 if blocked == "zero" else None
        pending_offer.save()
    assert client.get(reverse("offer", args=[pending_offer.pk])).status_code == 404
    assert client.post(reverse("visit_offer", args=[pending_offer.pk])).status_code == 404
    assert not InteractionEvent.objects.exists()


def test_store_uses_single_catalog_pagination(client, pending_offer):
    for index in range(24):
        page = RetailerProductPage.objects.create(
            source=pending_offer.variant.page.source,
            external_id=f"more-{index}",
            url=f"https://store.example/product/more-{index}",
            title=f"More {index}",
        )
        variant = RetailerVariant.objects.create(
            page=page,
            external_id=f"more-{index}",
            category=pending_offer.variant.category,
            title=f"More {index}",
            brand="Samsung",
            model="S24",
            attributes={},
            identity_hash=f"extra-{index}",
            status="review",
        )
        Offer.objects.create(variant=variant, seller=pending_offer.seller, price_toman=1000 + index)
    path = reverse("store", args=[pending_offer.seller.slug])
    all_ids = []
    for number, expected_count in ((1, 12), (2, 12), (3, 1)):
        response = client.get(path, {"page": number})
        page = response.context["page_obj"]
        assert page.paginator.count == 25 and len(page) == expected_count
        html = BeautifulSoup(response.content, "html.parser")
        assert len(html.select(".product-grid")) == 1
        assert len(html.select("nav.pagination")) == 1
        assert len(html.select("article.product-card")) == expected_count
        assert all("offer_page=" not in a["href"] for a in html.select("nav.pagination a"))
        all_ids.extend(row.pk for row in page)
    assert len(all_ids) == len(set(all_ids)) == 25
    legacy = client.get(path, {"offer_page": 2})
    assert legacy.context["page_obj"].number == 3
    assert len(legacy.context["page_obj"]) == 1


def test_offer_specs_escape_source_text_and_hide_internal_extraction_fields(client, pending_offer):
    variant = pending_offer.variant
    variant.title = "<script>unsafe title</script>"
    variant.attributes = {
        "storage_gb": "<script>unsafe spec</script>",
        "source_identity": {"adapter": "private-adapter", "model_raw": "internal-model"},
        "identity_conflicts": ["internal-conflict"],
    }
    variant.save(update_fields=["title", "attributes"])
    response = client.get(reverse("offer", args=[pending_offer.pk]))
    assert response.status_code == 200
    text = response.content.decode()
    assert "<script>unsafe" not in text
    assert "&lt;script&gt;unsafe title" in text
    assert "&lt;script&gt;unsafe spec" in text
    assert "private-adapter" not in text and "internal-conflict" not in text


def test_malformed_specs_do_not_block_observed_price(client, pending_offer):
    pending_offer.variant.attributes = ["malformed legacy data"]
    pending_offer.variant.save(update_fields=["attributes"])
    assert client.get(reverse("offer", args=[pending_offer.pk])).status_code == 200


def test_raw_offer_redirect_is_post_and_csrf_protected(pending_offer):
    browser = Client(enforce_csrf_checks=True)
    endpoint = reverse("visit_offer", args=[pending_offer.pk])
    assert browser.get(endpoint).status_code == 405
    assert browser.post(endpoint).status_code == 403
    offer_path = reverse("offer", args=[pending_offer.pk])
    browser.get(offer_path, secure=True)
    response = browser.post(
        endpoint,
        {"csrfmiddlewaretoken": browser.cookies["csrftoken"].value},
        secure=True,
        HTTP_REFERER=f"https://testserver{offer_path}",
    )
    assert response.status_code == 302 and response.url == pending_offer.variant.page.url


def test_explicit_demo_offer_stays_local_even_without_product(client, pending_offer, settings):
    settings.CATALOG_DEMO_ENABLED = True
    pending_offer.seller.is_demo = True
    pending_offer.seller.save(update_fields=["is_demo"])
    detail = client.get(reverse("offer", args=[pending_offer.pk]))
    assert detail.status_code == 200 and detail.context["is_demo_offer"]
    assert detail.context["source_url"] == ""
    assert 'href="https://store.example/product/one"' not in detail.content.decode()
    visited = client.post(reverse("visit_offer", args=[pending_offer.pk]))
    assert visited.status_code == 302 and visited.url == reverse("offer", args=[pending_offer.pk])


def test_store_without_prices_has_an_explicit_empty_state(client, pending_offer):
    pending_offer.price_toman = None
    pending_offer.save(update_fields=["price_toman"])
    response = client.get(reverse("store", args=[pending_offer.seller.slug]))
    assert response.status_code == 200
    assert BeautifulSoup(response.content, "html.parser").select_one(".empty-state h3")
