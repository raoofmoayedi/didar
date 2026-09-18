import json
import pickle

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from matching.ml import evaluate_model, load_dataset, load_model


class Command(BaseCommand):
    help = "Evaluate the persisted matcher on its untouched holdout or an external labeled dataset."

    def add_arguments(self, parser):
        parser.add_argument("--model", default=str(settings.MODEL_PATH))
        parser.add_argument("--dataset", help="Optional external, unseen-family JSON/JSONL labels")

    def handle(self, *args, **options):
        try:
            artifact = load_model(options["model"])
            if artifact is None:
                raise ValueError(
                    "No trained artifact. Run train_matcher with a dataset source first."
                )
            rows = load_dataset(options["dataset"]) if options["dataset"] else None
            metrics = evaluate_model(artifact, rows)
        except (
            ValueError,
            OSError,
            EOFError,
            ImportError,
            pickle.UnpicklingError,
            TypeError,
            AttributeError,
            KeyError,
            IndexError,
        ) as error:
            raise CommandError(str(error)) from error
        self.stdout.write(json.dumps(metrics, ensure_ascii=False, indent=2))
