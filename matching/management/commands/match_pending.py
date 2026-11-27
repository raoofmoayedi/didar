from django.core.management.base import BaseCommand

from matching.tasks import match_pending_variants


class Command(BaseCommand):
    help = "Match current source variants under the exact identity policy and optional LLM review."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=100)
        parser.add_argument("--no-llm", action="store_true")
        parser.add_argument(
            "--include-reviewed",
            action="store_true",
            help="Recheck pending, non-deferred reviews under the current exact identity policy.",
        )

    def handle(self, *args, **options):
        result = match_pending_variants(
            limit=max(1, options["limit"]),
            use_llm=not options["no_llm"],
            include_reviewed=options["include_reviewed"],
        )
        self.stdout.write(str(result))
