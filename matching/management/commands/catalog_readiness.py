import json

from django.core.management.base import BaseCommand, CommandError

from matching.readiness import catalog_readiness


class Command(BaseCommand):
    help = "Read-only price coverage, identity blockers and cross-store phone review candidates."

    def add_arguments(self, parser):
        parser.add_argument("--category", default="")
        parser.add_argument("--limit", type=int, default=10)
        parser.add_argument("--require-comparable", action="store_true")

    def handle(self, *args, **options):
        try:
            report = catalog_readiness(category=options["category"], limit=options["limit"])
        except ValueError as error:
            raise CommandError(str(error)) from error
        self.stdout.write(json.dumps(report, ensure_ascii=True, indent=2))
        if options["require_comparable"] and not report["comparable_products"]:
            raise CommandError("No products have qualified prices from two stores in this scope.")
