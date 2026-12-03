"""Explicitly reconsider unresolved machine reviews after parser/policy fixes."""

import json

from django.core.management.base import BaseCommand, CommandError

from catalog.models import RetailerVariant, Source
from matching.services import match_variant


class Command(BaseCommand):
    help = "Re-evaluate pending live reviews with current strict identity rules, without LLM calls."

    def add_arguments(self, parser):
        parser.add_argument("--source", help="Restrict to one enabled real source key")
        parser.add_argument("--limit", type=int, default=100)
        parser.add_argument("--dry-run", action="store_true", help="List selected variants only")

    def handle(self, *args, **options):
        if options["limit"] < 1:
            raise CommandError("limit must be positive")
        sources = Source.objects.filter(enabled=True, store__is_active=True, store__is_demo=False)
        if options["source"]:
            sources = sources.filter(key=options["source"])
            if not sources.exists():
                raise CommandError("Unknown, disabled or demo source")
        variants = (
            RetailerVariant.objects.filter(
                page__source__in=sources,
                is_current=True,
                human_verified=False,
                product__isnull=True,
                status="review",
                reviews__status="pending",
            )
            .distinct()
            .order_by("pk")[: options["limit"]]
        )
        results = []
        for variant in variants:
            if options["dry_run"]:
                results.append({"variant_id": variant.pk})
                continue
            decision = match_variant(variant, use_llm=False)
            variant.refresh_from_db()
            results.append(
                {
                    "variant_id": variant.pk,
                    "status": variant.status,
                    "product_id": variant.product_id,
                    "reason": getattr(decision, "reason", ""),
                }
            )
        self.stdout.write(
            json.dumps(
                {
                    "dry_run": options["dry_run"],
                    "selected": len(results),
                    "matched": sum(bool(r.get("product_id")) for r in results),
                    "results": results,
                }
            )
        )
