from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from catalog.models import (
    CatalogProduct,
    Category,
    MatchDecision,
    MatchLabel,
    Offer,
    PageSnapshot,
    PriceRecord,
    ProductFamily,
    Report,
    RetailerProductPage,
    RetailerVariant,
    ReviewTask,
    Source,
    Store,
)
from catalog.services.observed_pricing import public_observed_offers
from catalog.services.retention import prune_hidden_catalog
from ingestion.services import ingest_record
from ingestion.tasks import prune_hidden_catalog_task

pytestmark = pytest.mark.django_db


@pytest.fixture
def market(settings):
    settings.CATALOG_PHONE_MIN_PRICE_TOMAN = 10_000_000
    settings.CATALOG_AUDIO_MIN_PRICE_TOMAN = 1_000_000
    settings.CATALOG_WATCH_MIN_PRICE_TOMAN = 10_000_000
    settings.CATALOG_CONSOLE_MIN_PRICE_TOMAN = 20_000_000
    settings.CATALOG_ADMISSION_ENABLED = True
    settings.CATALOG_PRUNE_HIDDEN_ENABLED = True
    settings.CATALOG_HIDE_UNPRICED = True
    settings.CATALOG_NETWORK_ENABLED = False
    settings.CATALOG_DEMO_ENABLED = False
    settings.CATALOG_PUBLIC_CACHE_SECONDS = 0
    store = Store.objects.create(slug="retention", name="Retention Shop")
    source = Source.objects.create(
        key="retention", adapter="inline", store=store, base_url="https://shop.example"
    )
    return source


def listing(source, slug, key, price, *, product=None, current=True, page=None, history=None):
    category, _ = Category.objects.get_or_create(slug=slug, defaults={"name": slug})
    page = page or RetailerProductPage.objects.create(
        source=source, external_id=key, url=f"https://shop.example/{key}"
    )
    variant = RetailerVariant.objects.create(
        page=page,
        category=category,
        external_id=key,
        title=key,
        brand="test",
        model=key,
        identity_hash=key,
        product=product,
        is_current=current,
    )
    offer = Offer.objects.create(variant=variant, seller=source.store, price_toman=price)
    snapshot = PageSnapshot.objects.create(page=page, content_hash=key)
    PriceRecord.objects.create(
        offer=offer,
        snapshot=snapshot,
        price_toman=price if history is None else history,
        availability="in_stock",
        conditions={"price_kind": "cash", "condition": "new"},
        event_key=key,
    )
    return offer


def test_purge_all_hidden_catalog_and_keep_visible_history(market, django_user_model, client):
    phone = Category.objects.create(slug="phone", name="Phone")
    monitor = Category.objects.create(slug="monitor", name="Monitor")
    family = ProductFamily.objects.create(
        category=phone, title="cheap", brand="test", model="cheap", key="cheap"
    )
    cheap = CatalogProduct.objects.create(
        category=phone,
        family=family,
        title="cheap",
        brand="test",
        model="cheap",
        identity_key="cheap",
    )
    good = CatalogProduct.objects.create(
        category=monitor, title="good", brand="test", model="good", identity_key="good"
    )
    low = listing(market, "phone", "low", 9_999_999, product=cheap)
    high_sibling = listing(market, "phone", "high-sibling", 20_000_000, product=cheap)
    decision = MatchDecision.objects.create(
        variant=low.variant, product=cheap, method="manual", decision="approved"
    )
    MatchLabel.objects.create(variant=low.variant, product=cheap, decision=decision, label="same")
    ReviewTask.objects.create(variant=low.variant, suggested_product=cheap)
    user = django_user_model.objects.create_user(username="shopper")
    report = Report.objects.create(product=cheap, kind="other", message="A public report")
    boundary = listing(market, "phone", "boundary", 10_000_000)
    visible = listing(market, "monitor", "visible", 15_000_000, product=good)
    old = listing(market, "monitor", "old", 12_000_000, product=good, current=False)
    unpriced_history = listing(
        market, "monitor", "old-merchant-price", None, product=good, history=13_000_000
    )
    hidden = listing(market, "monitor", "hidden-option", None, page=visible.variant.page)
    router = listing(market, "network", "router", 30_000_000)
    watch = listing(market, "watch", "cheap-watch", 8_000_000)
    console = listing(market, "console", "cheap-console", 19_000_000)
    visible_ids = {boundary.pk, visible.pk}
    assert set(public_observed_offers().values_list("pk", flat=True)) == visible_ids
    before = Offer.objects.count()
    preview = prune_hidden_catalog()
    assert preview["removed"]["products"] == 1
    assert Offer.objects.count() == before

    result = prune_hidden_catalog_task()
    assert result["status"] == "applied"
    assert set(Offer.objects.values_list("pk", flat=True)) == (
        visible_ids | {old.pk, unpriced_history.pk}
    )
    assert set(public_observed_offers().values_list("pk", flat=True)) == visible_ids
    assert set(CatalogProduct.objects.values_list("pk", flat=True)) == {good.pk}
    assert PriceRecord.objects.count() == 4
    assert PageSnapshot.objects.count() == 4
    assert not ProductFamily.objects.filter(pk=family.pk).exists()
    assert not MatchDecision.objects.exists()
    assert not MatchLabel.objects.exists()
    assert not ReviewTask.objects.exists()
    assert Source.objects.filter(pk=market.pk).exists()
    assert django_user_model.objects.filter(pk=user.pk).exists()
    report.refresh_from_db()
    assert report.product_id is None
    for item in (low, high_sibling, hidden, router, watch, console):
        assert not RetailerVariant.objects.filter(pk=item.variant_id).exists()
        assert client.get(reverse("offer", args=[item.pk])).status_code == 404
    assert client.get(reverse("offer", args=[boundary.pk])).status_code == 200
    assert not any(prune_hidden_catalog()["removed"].values())
    with pytest.raises(ValidationError):
        PriceRecord.objects.all().delete()


def test_admission_skips_hidden_new_skus_and_prunes_a_real_price_drop(market):
    Category.objects.create(slug="phone", name="Phone")
    record = {
        "external_id": "phone",
        "url": "https://shop.example/phone",
        "title": "Samsung Galaxy A25",
        "category": "phone",
        "brand": "Samsung",
        "model": "Galaxy A25",
        "attributes": {"storage_gb": 128, "ram_gb": 8},
        "currency": "IRR",
        "variants": [
            {"external_id": "low", "price": 99_999_990},
            {"external_id": "unpriced", "price": None},
        ],
    }
    assert ingest_record(market, record) == []
    assert not RetailerProductPage.objects.exists()
    assert not PageSnapshot.objects.exists()

    record["variants"].append({"external_id": "valid", "price": 100_000_000})
    variants = ingest_record(market, record)
    assert [variant.external_id for variant in variants] == ["valid"]
    assert Offer.objects.get().price_toman == 10_000_000
    record["variants"][-1]["price"] = 99_000_000
    ingest_record(market, record)
    assert not public_observed_offers().exists()
    assert prune_hidden_catalog_task()["status"] == "applied"
    assert not Offer.objects.exists()
    assert not RetailerProductPage.objects.exists()
    assert not PageSnapshot.objects.exists()
    assert not PriceRecord.objects.exists()


def test_background_prune_skips_active_crawl(market):
    hidden = listing(market, "phone", "hidden", 5_000_000)
    Source.objects.filter(pk=market.pk).update(
        crawl_lease_token="active", crawl_lease_expires_at=timezone.now() + timedelta(minutes=5)
    )
    assert prune_hidden_catalog_task()["status"] == "busy"
    assert Offer.objects.filter(pk=hidden.pk).exists()


def test_new_hidden_skus_are_rejected_even_without_automatic_pruning(market, settings):
    settings.CATALOG_PRUNE_HIDDEN_ENABLED = False
    Category.objects.create(slug="phone", name="Phone")
    existing = listing(market, "phone", "existing", 5_000_000)
    record = {
        "external_id": "new",
        "url": "https://shop.example/new",
        "title": "Samsung Galaxy A25",
        "category": "phone",
        "brand": "Samsung",
        "model": "Galaxy A25",
        "attributes": {"storage_gb": 128, "ram_gb": 8},
        "currency": "IRR",
        "price": 50_000_000,
    }
    assert ingest_record(market, record) == []
    assert list(Offer.objects.values_list("pk", flat=True)) == [existing.pk]


def test_audio_price_floor_removes_only_ineligible_headphone_listings(market):
    low = listing(market, "audio", "cheap-headset", 999_999)
    boundary = listing(market, "audio", "boundary-headset", 1_000_000)
    other = listing(market, "monitor", "other-product", 500_000)
    assert set(public_observed_offers().values_list("pk", flat=True)) == {boundary.pk, other.pk}
    assert prune_hidden_catalog(apply=True)["removed"]["offers"] == 1
    assert not RetailerVariant.objects.filter(pk=low.variant_id).exists()
    assert set(Offer.objects.values_list("pk", flat=True)) == {boundary.pk, other.pk}
    record = {
        "external_id": "new-cheap-headset",
        "url": "https://shop.example/new-cheap-headset",
        "title": "Budget headset",
        "category": "audio",
        "brand": "test",
        "model": "headset",
        "price": 999_999,
        "currency": "IRT",
    }
    assert ingest_record(market, record) == []
    assert not RetailerProductPage.objects.filter(external_id="new-cheap-headset").exists()
