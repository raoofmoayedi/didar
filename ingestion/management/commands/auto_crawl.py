import json
import time

from django.core.management.base import BaseCommand, CommandError

from ingestion.merchants import discover_merchants
from ingestion.monitoring import crawl_health
from ingestion.tasks import crawl_due_sources


class Command(BaseCommand):
    help = "Discover phone shops on the web, crawl due sources and match products automatically."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--force-discovery", action="store_true")
        parser.add_argument("--discover-only", action="store_true")
        parser.add_argument("--max-stores", type=int, default=12)

    def report_health(self):
        try:
            report = crawl_health()
            summary = {
                "event": "crawl_health",
                "status": report["status"],
                "alert_count": report["alert_count"],
                "issues": [issue["code"] for issue in report["issues"]],
                "sources": [
                    {
                        "source": source["source"],
                        "issues": [issue["code"] for issue in source["issues"]],
                    }
                    for source in report["sources"]
                    if source["issues"]
                ],
            }
        except Exception as error:
            # Monitoring must never stop the worker or replace a crawl failure.
            # Exception text may contain connection details; log only its type.
            summary = {
                "event": "crawl_health",
                "status": "unavailable",
                "error_type": type(error).__name__,
            }
        self.stdout.write(json.dumps(summary, ensure_ascii=True))

    def handle(self, *args, **options):
        if not 1 <= options["max_stores"] <= 30:
            raise CommandError("max-stores must be between 1 and 30")
        force = options["force_discovery"]
        try:
            while True:
                # Discovery is optional intake. Its failure must not prevent
                # already configured shops from refreshing their prices.
                try:
                    result = discover_merchants(force=force, max_stores=options["max_stores"])
                except Exception as error:
                    result = {"status": "failed", "error_type": type(error).__name__}
                self.stdout.write(json.dumps(result, ensure_ascii=True))
                force = False
                if not options["discover_only"]:
                    try:
                        self.stdout.write(json.dumps(crawl_due_sources(), ensure_ascii=True))
                    except Exception as error:
                        self.stderr.write(str(error))
                        if options["once"]:
                            raise CommandError(str(error)) from error
                    finally:
                        self.report_health()
                if options["once"] or options["discover_only"]:
                    if result["status"] == "failed":
                        raise CommandError(
                            "Discovery failed; see recorded errors. Existing sources were retained."
                        )
                    return
                time.sleep(300)
        except KeyboardInterrupt:
            self.stdout.write("Automatic crawler stopped.")
