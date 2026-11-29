import json

from django.core.management.base import BaseCommand, CommandError

from matching.tasks import analyze_catalog_batches


class Command(BaseCommand):
    help = "Analyze missing catalog identity evidence in bounded free/CPU LLM batches."

    def add_arguments(self, parser):
        parser.add_argument(
            "--limit",
            type=int,
            default=100,
            help="Zero scans the complete catalog within request limits.",
        )
        parser.add_argument("--after-id", type=int, default=0)
        parser.add_argument("--category", default="")
        parser.add_argument("--source", default="")
        parser.add_argument("--batch-size", type=int, default=None)
        parser.add_argument("--max-requests", type=int, default=None)
        parser.add_argument(
            "--include-existing",
            action="store_true",
            help="Explicitly audit already recorded identity facts.",
        )

    def handle(self, *args, **options):
        if options["limit"] < 0 or options["after_id"] < 0:
            raise CommandError("limit and after-id must be nonnegative")
        try:
            result = analyze_catalog_batches(
                limit=options["limit"],
                after_id=options["after_id"],
                category=options["category"],
                source_key=options["source"],
                batch_size=options["batch_size"],
                max_requests=options["max_requests"],
                include_existing=options["include_existing"],
            )
        except ValueError as error:
            raise CommandError(str(error)) from error
        self.stdout.write(json.dumps(result, ensure_ascii=False, indent=2))
