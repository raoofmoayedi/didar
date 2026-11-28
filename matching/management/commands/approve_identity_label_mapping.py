from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from matching.label_mapping_approval import approve_identity_label_mapping


class Command(BaseCommand):
    help = "Approve a recorded LLM source-label mapping for reuse in subsequent crawls."

    def add_arguments(self, parser):
        parser.add_argument("--review-id", type=int, required=True)
        parser.add_argument("--label", required=True)
        parser.add_argument("--field", required=True)

    def handle(self, *args, **options):
        try:
            created = approve_identity_label_mapping(
                options["review_id"], options["label"], options["field"]
            )
        except ValidationError as error:
            raise CommandError(" ".join(error.messages)) from error
        self.stdout.write(
            "Mapping approved for subsequent crawls." if created else "Mapping already approved."
        )
