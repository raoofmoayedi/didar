from django.core.management.base import BaseCommand, CommandError

from matching.tasks import match_pending_variants


class Command(BaseCommand):
    help = "Match current source variants under the exact identity policy and optional LLM review."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=100)
        parser.add_argument(
            "--after-id", type=int, default=0, help="Resume after a source variant ID."
        )
        parser.add_argument("--no-llm", action="store_true")
        parser.add_argument(
            "--include-reviewed",
            action="store_true",
            help="Recheck pending, non-deferred reviews under the current exact identity policy.",
        )

    def handle(self, *args, **options):
        if options["after_id"] < 0:
            raise CommandError("after-id must be nonnegative")
        result = match_pending_variants(
            limit=max(1, options["limit"]),
            use_llm=not options["no_llm"],
            include_reviewed=options["include_reviewed"],
            after_id=options["after_id"],
        )
        self.stdout.write(str(result))
