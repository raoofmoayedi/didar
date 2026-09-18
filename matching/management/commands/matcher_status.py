import json

from django.conf import settings
from django.core.management.base import BaseCommand

from matching.status import matcher_status


class Command(BaseCommand):
    help = (
        "Report trusted local matcher status as JSON without training, evaluation, "
        "or database writes. Missing or unavailable models are valid status results."
    )
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument(
            "--model", default=str(settings.MODEL_PATH), help="Trusted local joblib artifact path"
        )

    def handle(self, *args, **options):
        self.stdout.write(
            json.dumps(matcher_status(options["model"]), ensure_ascii=False, indent=2)
        )
