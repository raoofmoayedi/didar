"""Live defaults must never publish demonstration records, even if still active."""

from io import StringIO
from unittest.mock import patch

import pytest
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse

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
from catalog.services.pricing import catalog_sellers, price_history, price_summary
from ingestion.services import ingest_record
from ingestion.tasks import crawl_due_sources, crawl_source_task

pytestmark = pytest.mark.django_db


@pytest.fixture
def mixed_catalog():
    category = Category.objects.create(slug="phone", name="موبایل")
    records = []
    for demo in (False, True):
        key = "fictional" if demo else "real"
        store = Store.objects.create(slug=key, name=key, is_demo=demo)
        source = Source.objects.create(store=store, key=key, adapter="import")
        product = CatalogProduct.objects.create(
            category=category,
            title=key,
            brand=key,
            model=key,
            identity_key=key,
            is_demo=demo,
        )
        page = RetailerProductPage.objects.create(source=source, external_id=key)
        variant = RetailerVariant.objects.create(
            page=page,
            external_id=key,
            category=category,
            title=key,
            product=product,
            identity_hash=key,
            status="matched",
        )
        offer = Offer.objects.create(
            variant=variant,
            seller=store,
            price_toman=1000 if demo else 2000,
            registration="registered",
        )
        PriceRecord.objects.create(
            offer=offer,
            price_toman=offer.price_toman,
            availability="in_stock",
            conditions={"registration": "registered", "condition": "new", "price_kind": "cash"},
            event_key=key,
        )
        records.append((product, store, source, offer))
    return records


def test_live_is_the_default_even_in_local_development():
    assert settings.CATALOG_DEMO_ENABLED is False


def test_active_demo_hidden_everywhere_with_real_catalog_preserved(client, mixed_catalog):
    (product, store, _, offer), (demo, demo_store, _, demo_offer) = mixed_catalog
    home = client.get(reverse("home"))
    assert [p.pk for p in home.context["products"]] == [product.pk]
    assert "product_count" not in home.context and "store_count" not in home.context
    assert list(home.context["categories"])[0].product_count == 1
    for url in (reverse("search"), reverse("category", args=["phone"])):
        response = client.get(url)
        assert [p.pk for p in response.context["page_obj"]] == [product.pk]
        assert list(response.context["brands"]) == ["real"]
        assert list(response.context["category_stores"]) == [store]
        assert "fictional" not in response.content.decode()
    data = client.get(reverse("api_search")).json()
    assert data["count"] == 1 and data["results"][0]["id"] == product.pk
    for name in ("product", "api_product", "api_history"):
        assert client.get(reverse(name, args=[demo.pk])).status_code == 404
        assert client.get(reverse(name, args=[product.pk])).status_code == 200
    assert "این صفحه پیدا نشد" in client.get(reverse("product", args=[demo.pk])).content.decode()
    assert "داده نمونه" not in home.content.decode()
    assert client.get(reverse("store", args=[demo_store.slug])).status_code == 404
    assert client.get(reverse("offer", args=[demo_offer.pk])).status_code == 404
    assert client.post(reverse("visit_offer", args=[demo_offer.pk])).status_code == 404
    assert client.get(reverse("offer", args=[offer.pk])).status_code == 200
    assert client.get(reverse("compare"), {"ids": f"{product.pk},{demo.pk}"}).status_code == 400
    assert (
        client.post(
            reverse("report"),
            {
                "product": demo.pk,
                "kind": "other",
                "message": "invalid public demo report",
            },
        ).status_code
        == 400
    )


@pytest.mark.parametrize("demo_origin", ["seller", "source"])
def test_demo_cannot_supply_live_price_history_or_offer(client, mixed_catalog, demo_origin):
    (product, store, _, _), (_, _, _, fake) = mixed_catalog
    # A mistaken cross-link must not bring synthetic prices into a real product.
    variant = fake.variant
    variant.product = product
    variant.save(update_fields=["product"])
    if demo_origin == "source":
        fake.seller = store
        fake.save(update_fields=["seller"])
    else:
        source = variant.page.source
        source.store = store
        source.save(update_fields=["store"])
    assert price_summary(product)["min_price"] == 2000
    assert [row["price"] for row in price_history(product)] == [2000]
    assert len(catalog_sellers([product])[product.pk]) == 1
    assert client.get(reverse("offer", args=[fake.pk])).status_code == 404
    assert client.post(reverse("visit_offer", args=[fake.pk])).status_code == 404


def test_live_activation_is_repeatable_and_preserves_real_data_and_history(mixed_catalog, settings):
    settings.CATALOG_NETWORK_ENABLED = True
    settings.CATALOG_CAMERA_ENABLED = True
    (real, store, source, _), (demo, demo_store, demo_source, _) = mixed_catalog
    history_ids = list(PriceRecord.objects.values_list("pk", flat=True))
    for _ in range(2):
        call_command("activate_live", stdout=StringIO())
    for obj in (real, store, source, demo, demo_store, demo_source):
        obj.refresh_from_db()
    assert real.is_active and store.is_active and source.enabled
    assert not demo.is_active and not demo_store.is_active and not demo_source.enabled
    assert list(PriceRecord.objects.values_list("pk", flat=True)) == history_ids
    assert Category.objects.count() == 11
    assert Category.objects.filter(slug="clothing", name="پوشاک").exists()


def test_digital_catalog_retires_clothing_and_keeps_mixed_store(client, settings, mixed_catalog):
    settings.CATALOG_CLOTHING_ENABLED = False
    (phone, mixed_store, mixed_source, _), _ = mixed_catalog
    clothing = Category.objects.create(slug="clothing", name="پوشاک")
    apparel_store = Store.objects.create(slug="apparel-only", name="Apparel only")
    apparel_source = Source.objects.create(
        store=apparel_store, key="apparel-only", adapter="clothing", crawl_lease_token="in-flight"
    )
    shirt = CatalogProduct.objects.create(category=clothing, title="Shirt", identity_key="shirt")
    offers = []
    for source in (apparel_source, mixed_source):
        page = RetailerProductPage.objects.create(source=source, external_id="shirt")
        variant = RetailerVariant.objects.create(
            page=page,
            external_id="shirt",
            category=clothing,
            title="Shirt",
            product=shirt if source == apparel_source else None,
            identity_hash="shirt",
        )
        offers.append(Offer.objects.create(variant=variant, seller=source.store, price_toman=3000))
    history = PriceRecord.objects.create(offer=offers[0], price_toman=3000, event_key="shirt")

    assert client.get(reverse("category", args=["clothing"])).status_code == 404
    assert client.get(reverse("product", args=[shirt.pk])).status_code == 404
    assert client.get(reverse("api_history", args=[shirt.pk])).status_code == 404
    for offer in offers:
        assert client.get(reverse("offer", args=[offer.pk])).status_code == 404
    search = client.get(reverse("search"))
    assert list(search.context["category_stores"]) == [mixed_store]
    assert list(search.context["nav_categories"].values_list("slug", flat=True)) == ["phone"]
    assert client.get(reverse("api_search")).json()["source_offer_count"] == 0

    for _ in range(2):
        call_command("activate_live", stdout=StringIO())
    for obj in (shirt, phone, mixed_store, mixed_source, apparel_store, apparel_source):
        obj.refresh_from_db()
    assert not shirt.is_active and not apparel_store.is_active and not apparel_source.enabled
    assert not apparel_source.crawl_lease_token
    assert phone.is_active and mixed_store.is_active and mixed_source.enabled
    assert not RetailerVariant.objects.filter(category=clothing, is_current=True).exists()
    assert PriceRecord.objects.filter(pk=history.pk).exists()


def test_digital_ingestion_skips_apparel_in_mixed_records(settings, mixed_catalog):
    settings.CATALOG_CLOTHING_ENABLED = False
    _, store, source, _ = mixed_catalog[0]
    source.base_url = "https://shop.example"
    source.save(update_fields=["base_url"])
    record = {
        "url": "https://shop.example/new",
        "title": "Mixed listing",
        "variants": [
            {"external_id": "shirt", "category": "clothing", "currency": "IRT", "price": 3000},
            {"external_id": "phone", "category": "phone", "currency": "IRT", "price": 4000},
        ],
    }
    variants = ingest_record(source, record)
    assert [variant.category.slug for variant in variants] == ["phone"]
    record["variants"] = record["variants"][:1]
    assert ingest_record(source, record) == []
    assert Offer.objects.filter(seller=store, variant__page__url=record["url"]).count() == 1


def test_retired_cameras_hidden_without_deleting_history(client, settings, mixed_catalog):
    settings.CATALOG_CAMERA_ENABLED = False
    phone, mixed_store, mixed_source, _ = mixed_catalog[0]
    category = Category.objects.create(slug="camera", name="Camera")
    camera_store = Store.objects.create(slug="camera-only", name="Camera only")
    camera_source = Source.objects.create(
        store=camera_store,
        key="camera-only",
        adapter="jsonld",
        config={"defaults": {"category": "camera"}},
    )
    product = CatalogProduct.objects.create(category=category, title="Camera", identity_key="camera")
    for source in (camera_source, mixed_source):
        page = RetailerProductPage.objects.create(source=source, external_id="camera")
        variant = RetailerVariant.objects.create(
            page=page,
            external_id="camera",
            category=category,
            title="Camera",
            identity_hash="camera",
            product=product,
        )
        offer = Offer.objects.create(variant=variant, seller=source.store, price_toman=30000000)
        assert client.get(reverse("offer", args=[offer.pk])).status_code == 404
    assert client.get(reverse("category", args=["camera"])).status_code == 404
    assert client.get(reverse("product", args=[product.pk])).status_code == 404
    assert "camera" not in client.get(reverse("search")).context["nav_categories"].values_list(
        "slug", flat=True
    )
    for _ in range(2):
        call_command("activate_live", stdout=StringIO())
    for obj in (phone, product, mixed_store, mixed_source, camera_store, camera_source):
        obj.refresh_from_db()
    assert phone.is_active and mixed_store.is_active and mixed_source.enabled
    assert not product.is_active and not camera_store.is_active and not camera_source.enabled
    assert RetailerVariant.objects.filter(category=category).count() == 2
    assert not RetailerVariant.objects.filter(category=category, is_current=True).exists()
    assert Offer.objects.filter(variant__category=category).count() == 2


def test_seed_requires_explicit_demo_mode():
    with pytest.raises(CommandError, match="CATALOG_DEMO_ENABLED"):
        call_command("seed_demo", stdout=StringIO())
    assert CatalogProduct.objects.count() == Store.objects.count() == 0


def test_scheduler_ignores_active_demo_sources(mixed_catalog):
    real_source = mixed_catalog[0][2]
    with patch("ingestion.tasks.crawl_source_task.delay") as dispatch:
        result = crawl_due_sources()
    assert result["scheduled"] == [real_source.pk]
    assert dispatch.call_count == 1
    with patch("ingestion.tasks.crawl_source") as crawl:
        assert crawl_source_task(mixed_catalog[1][2].pk)["status"] == "disabled"
    crawl.assert_not_called()
