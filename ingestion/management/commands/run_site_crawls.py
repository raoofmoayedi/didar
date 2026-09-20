"""Run approved proposals locally without doing network work in a web request."""

import json
import time

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from catalog.models import SiteSuggestion
from ingestion.tasks import crawl_due_sources


class Command(BaseCommand):
    help = "Schedule only administrator-approved site proposals; never discover or approve sites."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--poll-seconds", type=int, default=60)

    def handle(self, *args, **options):
        poll = options["poll_seconds"]
        if not 5 <= poll <= 3600:
            raise CommandError("poll-seconds must be between 5 and 3600")
        try:
            while True:
                try:
                    close_old_connections()
                    source_ids = list(
                        SiteSuggestion.objects.filter(
                            status=SiteSuggestion.Status.APPROVED,
                            source__enabled=True,
                            source__store__is_active=True,
                            source__store__is_demo=False,
                        ).values_list("source_id", flat=True)
                    )
                    result = crawl_due_sources(source_ids=source_ids)
                    self.stdout.write(
                        json.dumps(
                            {"event": "site_crawls", "eligible_sources": len(source_ids), **result},
                            ensure_ascii=True,
                        )
                    )
                    self.stdout.flush()
                except Exception as error:
                    # Exception messages may contain merchant URLs, connection
                    # credentials or response data. Detailed crawler evidence
                    # already belongs to its access-controlled CrawlRun records.
                    error_type = type(error).__name__
                    self.stderr.write(
                        json.dumps({"event": "site_crawls_failed", "error_type": error_type})
                    )
                    self.stderr.flush()
                    if options["once"]:
                        raise CommandError(
                            f"Approved-site scheduling failed ({error_type}); check crawl results."
                        ) from None
                if options["once"]:
                    return
                time.sleep(poll)
        except KeyboardInterrupt:
            self.stdout.write("Approved-site crawler stopped.")
