from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q

from catalog.models import CatalogProduct, Category, Offer, RetailerVariant, Source, Store
from catalog.profiles import PROFILES
from catalog.services.search_registry import refresh_search_registry


class Command(BaseCommand):
    help = "Initialize public categories and retire out-of-scope catalog entries."

    @transaction.atomic
    def handle(self, *args, **options):
        for order, (slug, profile) in enumerate(PROFILES.items()):
            if slug == "clothing" and not settings.CATALOG_CLOTHING_ENABLED:
                continue
            if slug == "network" and not settings.CATALOG_NETWORK_ENABLED:
                continue
            if slug == "camera" and not settings.CATALOG_CAMERA_ENABLED:
                continue
            Category.objects.get_or_create(
                slug=slug,
                defaults={
                    "name": profile["name"],
                    "icon": profile["icon"],
                    "order": order,
                    "schema_version": profile["version"],
                },
            )
        sources = Source.objects.filter(store__is_demo=True, enabled=True).update(enabled=False)
        products = CatalogProduct.objects.filter(is_demo=True, is_active=True).update(is_active=False)
        stores = Store.objects.filter(is_demo=True, is_active=True).update(is_active=False)
        self.stdout.write(
            self.style.SUCCESS(
                f"Live catalog ready; retired {products} demo products, {stores} demo stores, "
                f"{sources} demo sources. Historical evidence retained."
            )
        )
        if not settings.CATALOG_NETWORK_ENABLED:
            Source.objects.filter(config__defaults__category="network", enabled=True).update(
                enabled=False, crawl_lease_token="", crawl_lease_expires_at=None
            )
        if not settings.CATALOG_CAMERA_ENABLED:
            # Dedicated camera sources are retired; a mixed retailer keeps its
            # other categories. Keep historical snapshots and price observations.
            camera_sources = Source.objects.filter(
                Q(config__defaults__category="camera")
                | Q(
                    pk__in=RetailerVariant.objects.filter(category__slug="camera").values(
                        "page__source_id"
                    )
                )
            ).exclude(
                pk__in=RetailerVariant.objects.exclude(category__slug="camera").values(
                    "page__source_id"
                )
            )
            sources = camera_sources.update(
                enabled=False, crawl_lease_token="", crawl_lease_expires_at=None
            )
            stores = (
                Store.objects.filter(is_active=True, pk__in=camera_sources.values("store_id"))
                .exclude(pk__in=Source.objects.exclude(pk__in=camera_sources).values("store_id"))
                .exclude(
                    pk__in=Offer.objects.exclude(variant__category__slug="camera").values(
                        "seller_id"
                    )
                )
                .update(is_active=False)
            )
            products = CatalogProduct.objects.filter(category__slug="camera", is_active=True).update(
                is_active=False
            )
            variants = RetailerVariant.objects.filter(
                category__slug="camera", is_current=True
            ).update(is_current=False)
            self.stdout.write(
                self.style.SUCCESS(
                    f"Camera retired: {products} products, {variants} current variants, "
                    f"{sources} sources, {stores} stores. Historical evidence retained."
                )
            )
        if not settings.CATALOG_CLOTHING_ENABLED:
            clothing_sources = Source.objects.filter(adapter__in=("clothing", "modiseh"))
            sources = clothing_sources.filter(
                Q(enabled=True) | ~Q(crawl_lease_token="") | Q(crawl_lease_expires_at__isnull=False)
            ).update(enabled=False, crawl_lease_token="", crawl_lease_expires_at=None)
            stores = (
                Store.objects.filter(is_active=True, pk__in=clothing_sources.values("store_id"))
                .exclude(pk__in=Source.objects.exclude(pk__in=clothing_sources).values("store_id"))
                .exclude(
                    pk__in=Offer.objects.exclude(variant__category__slug="clothing").values(
                        "seller_id"
                    )
                )
                .update(is_active=False)
            )
            products = CatalogProduct.objects.filter(category__slug="clothing", is_active=True).update(
                is_active=False
            )
            variants = RetailerVariant.objects.filter(
                category__slug="clothing", is_current=True
            ).update(is_current=False)
            self.stdout.write(
                self.style.SUCCESS(
                    f"Clothing retired: {products} products, {variants} current variants, "
                    f"{sources} sources, {stores} stores. Historical evidence retained."
                )
            )
        if not settings.DEBUG:
            try:
                refresh_search_registry()
            except OSError:
                self.stderr.write(
                    "Search specification index could not be written; using declared fields."
                )
