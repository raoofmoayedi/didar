import json

from django.core.management.base import BaseCommand, CommandError

from ingestion.traffic import TrafficLimitReached, traffic_status


class Command(BaseCommand):
    help = "Show the shared crawler request budget and measured body traffic."

    def handle(self, *args, **options):
        try:
            status = traffic_status()
        except TrafficLimitReached as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps(status, indent=2))
