import json

from django.core.management.base import BaseCommand, CommandError

from matching.tasks import analyze_current_catalog


class Command(BaseCommand):
    help = "Analyze every current live SKU using the configured local or free LLM and recorded evidence."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=0, help="Zero scans the complete catalog.")
        parser.add_argument("--after-id", type=int, default=0)
        parser.add_argument("--category", default="")
        parser.add_argument("--source", default="")

    def handle(self, *args, **options):
        if options["limit"] < 0 or options["after_id"] < 0:
            raise CommandError("limit and after-id must be nonnegative")
        result = analyze_current_catalog(
            limit=options["limit"],
            after_id=options["after_id"],
            category=options["category"],
            source_key=options["source"],
        )
        self.stdout.write(json.dumps(result, ensure_ascii=False, indent=2))
