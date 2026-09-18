import json

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from catalog.models import MatchLabel, ModelRun
from matching.features import entity
from matching.ml import load_dataset, synthetic_dataset, train_model


class Command(BaseCommand):
    help = "Train calibrated logistic matcher using group-disjoint data. --synthetic is demonstration only."

    def add_arguments(self, parser):
        source = parser.add_mutually_exclusive_group(required=True)
        source.add_argument(
            "--synthetic", action="store_true", help="Train on clearly labeled demonstration data"
        )
        source.add_argument(
            "--dataset", help="Labeled JSON/JSONL with left/right entities and label 0/1"
        )
        source.add_argument(
            "--database-labels", action="store_true", help="Use active staff-reviewed MatchLabels"
        )
        parser.add_argument("--output", default=str(settings.MODEL_PATH))
        parser.add_argument("--seed", type=int, default=42)

    def handle(self, *args, **options):
        kind = "synthetic" if options["synthetic"] else "labeled"
        try:
            if options["synthetic"]:
                rows = synthetic_dataset(seed=options["seed"])
            elif options["dataset"]:
                rows = load_dataset(options["dataset"])
            else:
                queryset = MatchLabel.objects.select_related(
                    "variant__category", "product__category"
                ).order_by("pk")
                if "is_active" in {field.name for field in MatchLabel._meta.fields}:
                    queryset = queryset.filter(is_active=True)
                queryset = queryset.filter(
                    Q(decision__isnull=True) | Q(decision__reverted_at__isnull=True)
                )
                latest = {}
                for label in queryset:
                    if label.label not in ("same", "different"):
                        raise ValueError(
                            "Database labels must be same or different; unknown labels cannot be treated as negatives."
                        )
                    latest[(label.variant_id, label.product_id)] = label
                rows = [
                    {
                        "left": entity(label.variant),
                        "right": entity(label.product),
                        "label": int(label.label == "same"),
                    }
                    for label in latest.values()
                ]
            artifact = train_model(rows, options["output"], dataset_kind=kind, seed=options["seed"])
        except (ValueError, OSError) as error:
            raise CommandError(str(error)) from error
        ModelRun.objects.create(
            version=artifact["version"],
            artifact_path=str(options["output"]),
            metrics=artifact["metrics"],
            dataset_kind=kind,
        )
        if kind == "synthetic":
            self.stdout.write(
                self.style.WARNING(
                    "SYNTHETIC DEMO ONLY: these scores do not establish real-world accuracy; live offers cannot auto-match with this model."
                )
            )
        self.stdout.write(
            json.dumps(
                {
                    "version": artifact["version"],
                    "artifact": str(options["output"]),
                    **artifact["metrics"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
