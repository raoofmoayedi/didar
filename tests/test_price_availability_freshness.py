"""Stock claims need recent observations, independently of stored price amounts."""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from catalog.models import (
    BaseProduct,
    Category,
    Offer,
    ProductPage,
    ReviewTask,
    Source,
    SourceVariant,
    Store,
)
from web.templatetags.market import money
from web.views import decorate, pending_replacement_products

pytestmark = pytest.mark.django_db

UNAVAILABLE = "ناموجود در فروشگاه‌های بررسی‌شده"
UNVERIFIED = "قیمت به‌روز موجود نیست"
REPLACEMENT_REVIEW = "در انتظار بررسی مشخصات نسخهٔ جدید"


@pytest.fixture
def stock_market(settings, monkeypatch):
    settings.PRICE_MAX_AGE_HOURS = 6
    now = timezone.now()
    monkeypatch.setattr("web.views.timezone.now", lambda: now)
    category = Category.objects.create(slug="phone", name="موبایل")
    store = Store.objects.create(name="Synthetic stock test", slug="stock-test")
    source = Source.objects.create(
        store=store, key="stock-test", base_url="https://stock.example", adapter="inline"
    )
    product = BaseProduct.objects.create(
        category=category,
        title="Synthetic phone",
        brand="Example",
        model="Test",
        attributes={"storage_gb": 128, "ram_gb": 8, "package": "standard"},
        identity_key="stock-test-product",
    )
    page = ProductPage.objects.create(
        source=source, external_id="product", url="https://stock.example/product"
    )
    variant = SourceVariant.objects.create(
        page=page,
        external_id="variant",
        category=category,
        product=product,
        title=product.title,
        brand=product.brand,
        model=product.model,
        attributes=product.attributes,
        identity_hash=product.identity_key,
        status="matched",
    )
    offer = Offer.objects.create(
        variant=variant,
        seller=store,
        availability="out_of_stock",
        price_toman=20_000_000,
        registration="registered",
        last_seen_at=now,
    )
    return product, offer, now


@pytest.mark.parametrize("availability", ["out_of_stock", "discontinued"])
@pytest.mark.parametrize(
    ("offset_minutes", "expected"),
    [(-360, UNAVAILABLE), (0, UNAVAILABLE), (5, UNAVAILABLE), (-361, UNVERIFIED), (6, UNVERIFIED)],
)
def test_stock_claim_requires_recent_nonfuture_observation(
    client, stock_market, availability, offset_minutes, expected
):
    product, offer, now = stock_market
    observed_at = now + timedelta(minutes=offset_minutes)
    Offer.objects.filter(pk=offer.pk).update(availability=availability, last_seen_at=observed_at)
    response = client.get(reverse("category", args=[product.category.slug]))
    assert response.status_code == 200
    item = list(response.context["page_obj"])[0]
    assert item.min_price is None
    assert item.empty_price_label == expected
    if offset_minutes <= 5:
        assert item.display_price == offer.price_toman
        assert money(offer.price_toman) in response.content.decode()
        assert item.display_offer.is_stale == (offset_minutes < -360)
        assert "موجودی هنگام دریافت" in response.content.decode()
    else:
        assert item.display_price is None
        assert expected in response.content.decode()
    if expected == UNVERIFIED:
        assert UNAVAILABLE not in response.content.decode()
    offer.refresh_from_db()
    assert offer.price_toman == 20_000_000
    assert offer.last_seen_at == observed_at


@pytest.mark.parametrize(
    ("availability", "offset_minutes"),
    [
        ("unknown", 0),
        ("in_stock", 0),
        ("in_stock", -361),
        ("out_of_stock", -361),
        ("out_of_stock", 6),
    ],
)
def test_fresh_unavailable_offer_does_not_override_other_unverified_seller(
    client, stock_market, availability, offset_minutes
):
    product, offer, now = stock_market
    other_store = Store.objects.create(name="Second synthetic seller", slug="second-stock-test")
    Offer.objects.create(
        variant=offer.variant,
        seller=other_store,
        availability=availability,
        price_toman=None,
        registration="registered",
        last_seen_at=now + timedelta(minutes=offset_minutes),
    )
    response = client.get(reverse("category", args=[product.category.slug]))
    item = list(response.context["page_obj"])[0]
    assert item.min_price is None
    assert item.empty_price_label == UNVERIFIED
    assert UNAVAILABLE not in response.content.decode()


@pytest.mark.parametrize("registration", ["registered", "unknown"])
def test_fresh_price_and_registration_fallback_survive_stale_stock_observation(
    client, stock_market, registration
):
    product, offer, now = stock_market
    Offer.objects.filter(pk=offer.pk).update(last_seen_at=now - timedelta(days=2))
    seller = Store.objects.create(name="Fresh synthetic seller", slug="fresh-stock-test")
    fresh = Offer.objects.create(
        variant=offer.variant,
        seller=seller,
        availability="in_stock",
        price_toman=19_000_000,
        registration=registration,
        last_seen_at=now,
    )
    response = client.get(reverse("category", args=[product.category.slug]))
    item = list(response.context["page_obj"])[0]
    assert item.min_price == fresh.price_toman
    assert item.store_count == 1
    assert item.registration_unconfirmed == (registration == "unknown")
    assert item.price_source["seller"] == seller.name
    assert UNAVAILABLE not in response.content.decode()


def test_redecorating_clears_an_old_unavailability_label(stock_market):
    product, offer, now = stock_market
    assert decorate([product])[0].empty_price_label == UNAVAILABLE
    Offer.objects.filter(pk=offer.pk).update(last_seen_at=now - timedelta(days=2))
    assert decorate([product])[0].empty_price_label == UNVERIFIED


@pytest.fixture
def replacement_review(stock_market):
    product, offer, now = stock_market
    previous = offer.variant
    previous.is_current = False
    previous.save(update_fields=["is_current"])
    replacement = SourceVariant.objects.create(
        page=previous.page,
        external_id=previous.external_id,
        revision=previous.revision + 1,
        category=product.category,
        title=product.title,
        brand=product.brand,
        model=product.model,
        attributes={"storage_gb": 128, "ram_gb": 8},
        identity_hash="replacement-unverified-identity",
        status="review",
    )
    review = ReviewTask.objects.create(
        variant=replacement, status="pending", reason="Private technical review evidence"
    )
    Offer.objects.create(
        variant=replacement,
        seller=offer.seller,
        price_toman=19_000_000,
        registration="registered",
        availability="in_stock",
        last_seen_at=now,
    )
    return product, previous, replacement, review, now


@pytest.mark.parametrize("review_status", ["pending", "deferred"])
def test_retired_same_source_item_shows_price_without_review_approval(
    client, replacement_review, review_status
):
    product, previous, replacement, review, _ = replacement_review
    review.status = review_status
    review.save(update_fields=["status"])
    response = client.get(reverse("category", args=[product.category.slug]))
    item = list(response.context["page_obj"])[0]
    assert item.empty_price_label == REPLACEMENT_REVIEW
    assert REPLACEMENT_REVIEW not in response.content.decode()
    assert "تطبیق مشخصات بررسی نشده" in response.content.decode()
    assert money(19_000_000) in response.content.decode()
    assert review.reason not in response.content.decode()
    assert item.min_price is None and item.store_count == 0
    assert item.display_price == 19_000_000 and item.display_store_count == 1
    assert item.price_source["url"] == replacement.page.url
    assert item.source_links == []
    replacement.refresh_from_db()
    previous.refresh_from_db()
    assert replacement.product_id is None
    assert previous.product_id == product.pk and not previous.is_current


@pytest.mark.parametrize(
    "mismatch",
    [
        "external_id",
        "page",
        "older_revision",
        "not_current",
        "not_in_review",
        "resolved_review",
        "resolved_timestamp",
        "other_product",
        "disabled_source",
        "inactive_store",
        "demo_source",
    ],
)
def test_review_explanation_requires_exact_live_retired_item_lineage(replacement_review, mismatch):
    product, previous, replacement, review, now = replacement_review
    if mismatch == "external_id":
        replacement.external_id = "unrelated-item"
    elif mismatch == "page":
        replacement.page = ProductPage.objects.create(
            source=previous.page.source,
            external_id="other-page",
            url="https://stock.example/other-product",
        )
    elif mismatch == "older_revision":
        previous.revision = replacement.revision + 1
        previous.save(update_fields=["revision"])
    elif mismatch == "not_current":
        replacement.is_current = False
    elif mismatch == "not_in_review":
        replacement.status = "unmatched"
    elif mismatch == "resolved_review":
        review.status = "resolved"
        review.save(update_fields=["status"])
    elif mismatch == "resolved_timestamp":
        review.resolved_at = now
        review.save(update_fields=["resolved_at"])
    elif mismatch == "other_product":
        replacement.product = BaseProduct.objects.create(
            category=product.category,
            title="Different product",
            brand="Example",
            model="Different",
            identity_key="different-product",
        )
    elif mismatch == "disabled_source":
        Source.objects.filter(pk=previous.page.source_id).update(enabled=False)
    elif mismatch == "inactive_store":
        Store.objects.filter(pk=previous.page.source.store_id).update(is_active=False)
    elif mismatch == "demo_source":
        Store.objects.filter(pk=previous.page.source.store_id).update(is_demo=True)
    replacement.save()
    assert decorate([product])[0].empty_price_label == UNVERIFIED


@pytest.mark.parametrize(
    ("availability", "price", "expected"),
    [
        ("in_stock", 18_000_000, UNVERIFIED),
        ("out_of_stock", 18_000_000, UNAVAILABLE),
        ("unknown", None, UNVERIFIED),
        ("in_stock", None, UNVERIFIED),
    ],
)
def test_current_observation_takes_precedence_over_pending_replacement(
    replacement_review, availability, price, expected
):
    product, previous, _, _, now = replacement_review
    verified = SourceVariant.objects.create(
        page=previous.page,
        external_id="still-verified-item",
        category=product.category,
        title=product.title,
        brand=product.brand,
        model=product.model,
        identity_hash=product.identity_key,
        product=product,
        status="matched",
    )
    Offer.objects.create(
        variant=verified,
        seller=previous.page.source.store,
        price_toman=price,
        registration="registered",
        availability=availability,
        last_seen_at=now,
    )
    item = decorate([product])[0]
    assert item.empty_price_label == expected
    assert item.min_price == (price if availability == "in_stock" else None)
    assert item.store_count == int(availability == "in_stock" and price is not None)


def test_pending_replacement_lookup_batches_products_without_cross_product_leakage(
    replacement_review, django_assert_num_queries
):
    product, _, _, _, _ = replacement_review
    unrelated = BaseProduct.objects.create(
        category=product.category,
        title="Unrelated product",
        brand="Example",
        model="Unrelated",
        identity_key="unrelated-product",
    )
    with django_assert_num_queries(1):
        assert pending_replacement_products([product, unrelated]) == {product.pk}


@pytest.mark.parametrize("same_item", [True, False])
def test_product_detail_explains_only_its_own_pending_replacement(
    client, replacement_review, same_item
):
    product, _, replacement, _, _ = replacement_review
    if not same_item:
        replacement.external_id = "another-source-item"
        replacement.save(update_fields=["external_id"])
    response = client.get(reverse("product", args=[product.pk]))
    assert response.status_code == 200
    assert response.context["price_review_pending"] == same_item
    assert REPLACEMENT_REVIEW not in response.content.decode()
    if same_item:
        assert "تطبیق مشخصات بررسی نشده" in response.content.decode()
        assert money(19_000_000) in response.content.decode()
        assert response.context["observed_headline"].price_toman == 19_000_000
        assert response.context["price_source"]["url"] == replacement.page.url
    else:
        assert response.context["observed_headline"] is None
        assert response.context["price_source"] is None
    assert response.context["summary"]["min_price"] is None
    assert response.context["display_summary"]["min_price"] is None
    assert list(response.context["offers"]) == []


def test_source_price_is_available_in_search_filters_and_api(client, replacement_review):
    product, _, replacement, review, _ = replacement_review
    review.delete()
    replacement.status = "unmatched"
    replacement.save(update_fields=["status"])
    response = client.get(reverse("search"), {"max_price": 19_000_000, "sort": "price_asc"})
    items = list(response.context["page_obj"])
    assert [item.pk for item in items] == [product.pk]
    assert items[0].display_price == 19_000_000 and items[0].min_price is None
    assert client.get(reverse("search"), {"max_price": 18_000_000}).context["result_count"] == 0
    data = client.get(reverse("api_product", args=[product.pk])).json()
    assert data["min_price"] is None and data["offers"] == []
    assert data["display_price"] == 19_000_000
    assert data["display_price_kind"] == "observed"
    assert data["observed_offers"][0]["match_confirmed"] is False
    assert data["observed_offers"][0]["source_url"] == replacement.page.url
    result = client.get(reverse("api_search"), {"max_price": 19_000_000}).json()["results"][0]
    assert result["display_price"] == 19_000_000 and result["min_price"] is None
    filtered = client.get(reverse("api_product", args=[product.pk]), {"color": "white"}).json()
    assert filtered["display_price"] is None and filtered["observed_offers"] == []
    replacement.refresh_from_db()
    assert replacement.product_id is None


def test_observed_price_does_not_override_verified_comparison(client, replacement_review):
    product, previous, _, _, now = replacement_review
    confirmed = SourceVariant.objects.create(
        page=previous.page,
        external_id="confirmed",
        category=product.category,
        title=product.title,
        brand=product.brand,
        model=product.model,
        attributes=product.attributes,
        product=product,
        status="matched",
        identity_hash="confirmed",
    )
    offer = Offer.objects.create(
        variant=confirmed,
        seller=previous.page.source.store,
        price_toman=21_000_000,
        registration="registered",
        availability="in_stock",
        last_seen_at=now,
    )
    response = client.get(reverse("product", args=[product.pk]))
    assert response.context["display_summary"]["min_price"] == 21_000_000
    assert response.context["observed_headline"] is None
    assert [row.pk for row in response.context["offers"]] == [offer.pk]
    assert [row.price_toman for row in response.context["observed_offers"]] == [19_000_000]
    assert money(19_000_000) in response.content.decode()
    assert money(21_000_000) in response.content.decode()


def test_detail_filter_mismatch_is_not_reported_as_pending_revision(client, replacement_review):
    product, previous, _, _, now = replacement_review
    verified = SourceVariant.objects.create(
        page=previous.page,
        external_id="verified-black-item",
        category=product.category,
        title=product.title,
        brand=product.brand,
        model=product.model,
        identity_hash=product.identity_key,
        product=product,
        status="matched",
    )
    Offer.objects.create(
        variant=verified,
        seller=previous.page.source.store,
        price_toman=18_000_000,
        registration="registered",
        availability="in_stock",
        color="black",
        last_seen_at=now,
    )
    response = client.get(reverse("product", args=[product.pk]), {"color": "white"})
    assert response.status_code == 200
    assert response.context["price_review_pending"] is False
    assert response.context["display_summary"]["min_price"] is None
    assert list(response.context["offers"]) == []
    assert response.context["offer_form"].cleaned_data["color"] == "white"


def test_invalid_detail_filters_do_not_claim_revision_caused_missing_price(
    client, replacement_review
):
    product = replacement_review[0]
    response = client.get(reverse("product", args=[product.pk]), {"condition": "invalid"})
    assert response.status_code == 400
    assert response.context["price_review_pending"] is False
