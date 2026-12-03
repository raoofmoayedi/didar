"""Register complete, source-proven public variants without crawling or LLM."""

import json
from collections import Counter

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand
from django.db.models import Exists, OuterRef

from catalog.models import RetailerVariant, ReviewTask
from catalog.services.observed_pricing import public_observed_offers
from matching.exact_catalog import _source_proof, exact_identity_for
from matching.services import match_variant


class Command(BaseCommand):
    help = "Preview complete catalog identities; --apply links only source-proven eligible rows."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--category")

    def handle(self, *args, **options):
        scope = (
            RetailerVariant.objects.filter(
                pk__in=public_observed_offers(unlinked_only=True).order_by().values("variant_id"),
                human_verified=False,
                status__in=("unmatched", "review"),
            )
            .annotate(
                deferred=Exists(
                    ReviewTask.objects.filter(variant_id=OuterRef("pk"), status="deferred")
                )
            )
            .filter(deferred=False)
            .select_related("category", "page__source__store")
            .order_by("pk")
        )
        if options["category"]:
            scope = scope.filter(category__slug=options["category"])
        complete, ready = Counter(), Counter()
        blocked, outcomes = Counter(), Counter()
        keys = set()
        ids = []
        for variant in scope.iterator(chunk_size=200):
            identity = exact_identity_for(variant)
            category = variant.category.slug
            if not identity.eligible:
                continue
            complete[category] += 1
            if identity.attributes.get("authenticity") == "replica":
                blocked["replica"] += 1
                continue
            if not _source_proof(variant, identity):
                blocked["source_evidence"] += 1
                continue
            ready[category] += 1
            ids.append(variant.pk)
            keys.add(identity.key)
        if options["apply"]:
            for pk in ids:
                variant = scope.filter(pk=pk).first()
                if variant is None:
                    continue
                try:
                    if exact_identity_for(variant).eligible and _source_proof(variant):
                        result = match_variant(variant, use_llm=False)
                        outcomes[result.reason] += 1
                except ValidationError:
                    outcomes["concurrent_change"] += 1
        self.stdout.write(
            json.dumps(
                {
                    "mode": "apply" if options["apply"] else "preview",
                    "complete_by_category": dict(complete),
                    "ready_by_category": dict(ready),
                    "blocked": dict(blocked),
                    "ready_distinct_keys": len(keys),
                    "linked": (
                        RetailerVariant.objects.filter(pk__in=ids, product__isnull=False).count()
                        if options["apply"]
                        else 0
                    ),
                    "outcomes": dict(outcomes),
                },
                ensure_ascii=False,
            )
        )
