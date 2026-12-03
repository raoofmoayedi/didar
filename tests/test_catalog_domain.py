import pytest
from django.contrib.auth.models import Group, Permission
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor


@pytest.mark.django_db(transaction=True)
def test_catalog_domain_migration_preserves_records_and_permissions():
    call_command("migrate", "catalog", "0010", verbosity=0)
    try:
        state = MigrationExecutor(connection).loader.project_state(
            [("catalog", "0010_product_rating")]
        )

        def model(name):
            return state.apps.get_model("catalog", name)

        category = model("Category").objects.create(slug="phone", name="Phone")
        store = model("Store").objects.create(name="Shop", slug="shop")
        source = model("Source").objects.create(store=store, key="shop")
        product = model("BaseProduct").objects.create(
            category=category, title="Test", brand="Brand", model="Model", identity_key="a"
        )
        page = model("ProductPage").objects.create(
            source=source, external_id="1", url="https://example.invalid/p/1"
        )
        variant = model("SourceVariant").objects.create(
            page=page,
            external_id="1",
            category=category,
            title="Test",
            brand="Brand",
            model="Model",
            identity_hash="b",
            product=product,
        )
        offer = model("Offer").objects.create(variant=variant, seller=store, price_toman=100000000)
        price = model("PriceObservation").objects.create(
            offer=offer, price_toman=100000000, availability="in_stock", event_key="1"
        )
        permission = Permission.objects.get(
            content_type__app_label="catalog", codename="change_baseproduct"
        )
        group = Group.objects.create(name="Catalog managers")
        group.permissions.add(permission)
        call_command("migrate", "catalog", "0015", verbosity=0)
        from catalog.models import (
            CatalogProduct,
            Offer,
            PriceRecord,
            RetailerProductPage,
            RetailerVariant,
        )

        assert CatalogProduct.objects.get(pk=product.pk).title == "Test"
        assert RetailerProductPage.objects.get(pk=page.pk).source_id == source.pk
        assert RetailerVariant.objects.get(pk=variant.pk).product_id == product.pk
        assert Offer.objects.get(pk=offer.pk).variant_id == variant.pk
        assert PriceRecord.objects.get(pk=price.pk).price_toman == 100000000
        assert group.permissions.get(pk=permission.pk).codename == "change_catalogproduct"
        call_command("migrate", "catalog", "0010", verbosity=0)
        state = MigrationExecutor(connection).loader.project_state(
            [("catalog", "0010_product_rating")]
        )
        assert model("BaseProduct").objects.get(pk=product.pk).title == "Test"
        assert model("PriceObservation").objects.get(pk=price.pk).price_toman == 100000000
        assert group.permissions.get(pk=permission.pk).codename == "change_baseproduct"
    finally:
        call_command("migrate", "catalog", "0015", verbosity=0)
