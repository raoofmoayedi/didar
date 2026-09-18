import json

from django.core.management.base import BaseCommand, CommandError
from django.core.serializers.json import DjangoJSONEncoder

from ingestion.monitoring import crawl_health


class Command(BaseCommand):
    help = "Read-only crawler/data freshness report. Exit with code 1 when an alert is present."

    def add_arguments(self, parser):
        parser.add_argument(
            "--report-only", action="store_true", help="Report alerts with exit code 0."
        )

    def handle(self, *args, **options):
        report = crawl_health()
        # ASCII JSON remains valid UTF-8 and also works with Windows legacy consoles.
        self.stdout.write(json.dumps(report, cls=DjangoJSONEncoder, ensure_ascii=True, indent=2))
        if report["alert_count"] and not options["report_only"]:
            raise CommandError(f"Crawler monitoring reported {report['alert_count']} alert(s).")
