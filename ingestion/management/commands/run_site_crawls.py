"""Refresh local sources without discovering sites or crawling in a web request."""

import json
import time

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from catalog.models import SiteSuggestion, Source
from ingestion.tasks import crawl_due_sources


class Command(BaseCommand):
    help = (
        "Refresh approved site proposals, or all existing configured sources with --all-configured. "
        "Never discover or approve sites."
    )

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--poll-seconds", type=int, default=60)
        parser.add_argument(
            "--all-configured",
            action="store_true",
            help="Also refresh active real sources configured before the site-proposal workflow.",
        )

    def handle(self, *args, **options):
        poll = options["poll_seconds"]
        if not 5 <= poll <= 3600:
            raise CommandError("poll-seconds must be between 5 and 3600")
        scope = "all_configured" if options["all_configured"] else "approved_only"
        try:
            while True:
                try:
                    close_old_connections()
                    sources = Source.objects.filter(
                        enabled=True, store__is_active=True, store__is_demo=False
                    )
                    if not options["all_configured"]:
                        sources = sources.filter(
                            site_suggestion__status=SiteSuggestion.Status.APPROVED
                        )
                    source_ids = list(sources.order_by("pk").values_list("pk", flat=True))
                    result = crawl_due_sources(source_ids=source_ids)
                    self.stdout.write(
                        json.dumps(
                            {
                                "event": "site_crawls",
                                "scope": scope,
                                "eligible_sources": len(source_ids),
                                **result,
                            },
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
                        json.dumps(
                            {
                                "event": "site_crawls_failed",
                                "scope": scope,
                                "error_type": error_type,
                            }
                        )
                    )
                    self.stderr.flush()
                    if options["once"]:
                        raise CommandError(
                            f"Site scheduling failed ({error_type}); check crawl results."
                        ) from None
                if options["once"]:
                    return
                time.sleep(poll)
        except KeyboardInterrupt:
            self.stdout.write("Approved-site crawler stopped.")
