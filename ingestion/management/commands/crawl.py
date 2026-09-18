import json

from django.core.management.base import BaseCommand, CommandError

from catalog.models import Source
from ingestion.services import crawl_source


class Command(BaseCommand):
    help = (
        "Crawl configured sources. Dry-run validates records without database writes or matching."
    )

    def add_arguments(self, parser):
        parser.add_argument("--source", help="Explicit source key; otherwise all enabled sources")
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        sources = Source.objects.select_related("store").order_by("key")
        if options["source"]:
            sources = sources.filter(key=options["source"])
            if not sources.exists():
                raise CommandError(f"Unknown source: {options['source']}")
        else:
            sources = sources.filter(enabled=True, store__is_active=True)
        failed = 0
        for source in sources:
            result = crawl_source(source, dry_run=options["dry_run"])
            self.stdout.write(json.dumps(result, ensure_ascii=False))
            failed += result["failed"]
        if failed:
            raise CommandError(f"{failed} crawl/record failure(s); see recorded errors above")
