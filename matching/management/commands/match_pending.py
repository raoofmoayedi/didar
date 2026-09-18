from django.core.management.base import BaseCommand

from matching.tasks import match_pending_variants


class Command(BaseCommand):
    help = "Route unmatched current source variants through ML, optional LLM, and staff review."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=100)
        parser.add_argument("--no-llm", action="store_true")

    def handle(self, *args, **options):
        result = match_pending_variants(
            limit=max(1, options["limit"]), use_llm=not options["no_llm"]
        )
        self.stdout.write(str(result))
