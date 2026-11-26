import json

from django.core.management.base import BaseCommand, CommandError

from catalog.models import Source
from ingestion.product_images import cache_source_images


class Command(BaseCommand):
    help = "Backfill or refresh cached photos from configured public product sources."

    def add_arguments(self, parser):
        parser.add_argument("--source", help="Only refresh the specified source key")

    def handle(self, *args, **options):
        sources = Source.objects.filter(enabled=True, store__is_active=True, store__is_demo=False)
        if options["source"]:
            sources = sources.filter(key=options["source"])
            if not sources.exists():
                raise CommandError("Unknown or inactive live source")
        for source in sources.order_by("pk"):
            if isinstance(source.config, dict) and source.config.get("cache_images") is True:
                summary = cache_source_images(source)
                self.stdout.write(json.dumps({"source": source.key, **summary}))
