"""Inspect how much of the current live catalog has an exact, corroborated identity."""

import json
from collections import Counter, defaultdict

from django.core.management.base import BaseCommand, CommandError

from catalog.exact_identity import EXACT_CONTRACT
from catalog.models import SourceVariant
from matching.exact_catalog import _source_proof, exact_identity_for


class Command(BaseCommand):
    help = "Read-only exact identity audit; does not call models or change memberships."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=5000)
        parser.add_argument("--category")

    def handle(self, *args, **options):
        if options["limit"] < 1:
            raise CommandError("limit must be positive")
        variants = (
            SourceVariant.objects.filter(
                is_current=True,
                page__source__enabled=True,
                page__source__store__is_active=True,
                page__source__store__is_demo=False,
            )
            .select_related("category", "page__source__store", "product__category")
            .order_by("pk")
        )
        if options["category"]:
            variants = variants.filter(category__slug=options["category"])
        total = variants.count()
        counts = dict.fromkeys(
            (
                "scanned",
                "complete_identity",
                "source_evidence_verified",
                "already_linked",
                "linked_requiring_review",
            ),
            0,
        )
        missing, results = Counter(), defaultdict(set)
        mismatched_examples = []
        for variant in variants[: options["limit"]].iterator(chunk_size=200):
            counts["scanned"] += 1
            identity = exact_identity_for(variant)
            proof = None
            if identity.eligible:
                counts["complete_identity"] += 1
                proof = _source_proof(variant)
                if proof:
                    counts["source_evidence_verified"] += 1
                    results[identity.key].add(variant.page.source.store_id)
            else:
                for field in (*identity.missing, *identity.errors):
                    missing[f"{variant.category.slug}.{field}"] += 1
            if variant.product_id:
                counts["already_linked"] += 1
                canonical = exact_identity_for(variant.product)
                if (
                    not identity.eligible
                    or not proof
                    or variant.product.attributes.get("identity_contract") != EXACT_CONTRACT
                    or identity.key != canonical.key
                    or canonical.key != variant.product.identity_key
                ):
                    counts["linked_requiring_review"] += 1
                    if len(mismatched_examples) < 20:
                        mismatched_examples.append(variant.pk)
        data = {
            "total_current": total,
            **dict(counts),
            "complete_independent_groups": sum(len(stores) >= 2 for stores in results.values()),
            "missing_or_invalid_fields": dict(missing.most_common(40)),
            "linked_requiring_review_examples": mismatched_examples,
        }
        self.stdout.write(json.dumps(data, ensure_ascii=False, indent=2))
