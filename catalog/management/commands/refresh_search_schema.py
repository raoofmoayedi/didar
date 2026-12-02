from django.core.management.base import BaseCommand

from catalog.services.search_registry import refresh_search_registry, search_registry


class Command(BaseCommand):
    help = "Refresh the compact search field registry from canonical recorded attributes."

    def handle(self, *args, **options):
        refresh_search_registry(force=True)
        registry = search_registry()
        self.stdout.write(
            self.style.SUCCESS(
                f"Search schema: {len(registry)} categories, {len({f for v in registry.values() for f in v})} fields."
            )
        )
