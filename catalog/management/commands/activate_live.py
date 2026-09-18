from django.core.management.base import BaseCommand
from django.db import transaction

from catalog.models import BaseProduct, Category, Source, Store
from catalog.profiles import PROFILES


class Command(BaseCommand):
    help = "Initialize real catalog categories and retire demo data without deleting history."

    @transaction.atomic
    def handle(self, *args, **options):
        for order, (slug, profile) in enumerate(PROFILES.items()):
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
        products = BaseProduct.objects.filter(is_demo=True, is_active=True).update(is_active=False)
        stores = Store.objects.filter(is_demo=True, is_active=True).update(is_active=False)
        self.stdout.write(
            self.style.SUCCESS(
                f"Live catalog ready; retired {products} demo products, {stores} demo stores, "
                f"{sources} demo sources. Historical evidence retained."
            )
        )
