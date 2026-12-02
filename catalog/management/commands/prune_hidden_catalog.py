import json

from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from catalog.services.retention import prune_hidden_catalog


class Command(BaseCommand):
    help = "Preview or permanently remove catalog records outside public visibility."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Permanently delete records.")
        parser.add_argument(
            "--compact", action="store_true", help="Reclaim freed space in a local SQLite database."
        )

    def handle(self, *args, **options):
        if options["compact"] and (not options["apply"] or connection.vendor != "sqlite"):
            raise CommandError("--compact requires --apply and SQLite.")
        result = prune_hidden_catalog(apply=options["apply"])
        self.stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True))
        if result["status"] == "busy":
            raise CommandError("A catalog crawl is active; run again after it finishes.")
        if options["compact"]:
            with connection.cursor() as cursor:
                cursor.execute("VACUUM")
