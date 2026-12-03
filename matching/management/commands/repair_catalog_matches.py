"""Re-evaluate the public catalog from saved evidence; never fetch or call a model."""

import json
from collections import Counter, defaultdict

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand
from django.db.models import Prefetch

from catalog.models import CatalogProduct, Offer, PriceRecord, RetailerVariant
from catalog.services.observed_pricing import public_observed_offers
from catalog.source_scope import is_source_scoped
from matching.exact_catalog import (
    _catalog_candidates,
    _source_proof,
    _usable_canonical,
    exact_identity_for,
)
from matching.services import match_variant
from matching.source_groups import source_option_proof


class Command(BaseCommand):
    help = "Preview or apply verified global and marketplace-local catalog matches."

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
            .exclude(reviews__status="deferred")
            .select_related("category", "page__source__store")
            .order_by("pk")
        )
        if options["category"]:
            scope = scope.filter(category__slug=options["category"])
        # Only the newest candidate snapshot per offer is preloaded. Evidence
        # verification falls back to history if that candidate is unsuitable.
        audit_scope = scope.prefetch_related(
            Prefetch(
                "offers",
                queryset=Offer.objects.select_related("seller").prefetch_related(
                    Prefetch(
                        "observations",
                        queryset=PriceRecord.objects.filter(snapshot__isnull=False)
                        .select_related("snapshot")
                        .order_by("-observed_at", "-pk")[:1],
                        to_attr="_repair_latest_evidence",
                    )
                ),
                to_attr="_repair_offers",
            )
        )
        scanned, exact_ready, scoped_ready, blocked = Counter(), Counter(), Counter(), Counter()
        exact_ids = []
        exact_keys = set()
        groups = defaultdict(list)
        for variant in audit_scope.iterator(chunk_size=200):
            category = variant.category.slug
            scanned[category] += 1
            identity = exact_identity_for(variant)
            if identity.errors or identity.attributes.get("authenticity") == "replica":
                blocked["conflict"] += 1
                continue
            if identity.eligible and _source_proof(variant, identity):
                products = _catalog_candidates(variant, identity)
                if len(products) > 1 or any(
                    not _usable_canonical(product, variant, identity) for product in products
                ):
                    blocked["canonical_conflict"] += 1
                    continue
                exact_ready[category] += 1
                exact_ids.append(variant.pk)
                exact_keys.add(identity.key)
                continue
            option = source_option_proof(variant)
            if not option:
                blocked["missing_identity_or_proof"] += 1
                continue
            groups[option["scope"]["key"]].append((variant.pk, category, option["merchant"]))
        existing = {
            product.identity_key: product
            for product in CatalogProduct.objects.filter(identity_key__in=groups)
        }
        scoped_ids = []
        scoped_groups = Counter()
        for key, members in groups.items():
            if key in existing and (
                not existing[key].is_active or not is_source_scoped(existing[key])
            ):
                blocked["canonical_conflict"] += len(members)
                continue
            if key not in existing and len({merchant for _, _, merchant in members}) < 2:
                blocked["no_confirmed_peer"] += len(members)
                continue
            scoped_groups[members[0][1]] += 1
            for pk, category, _ in members:
                scoped_ready[category] += 1
                scoped_ids.append(pk)
        outcomes = Counter()
        if options["apply"]:
            for pk in [*exact_ids, *scoped_ids]:
                variant = scope.filter(pk=pk).first()
                if variant is None:
                    continue
                try:
                    result = match_variant(variant, use_llm=False)
                    outcomes[result.reason] += 1
                except ValidationError:
                    outcomes["concurrent_change_or_conflict"] += 1
        self.stdout.write(
            json.dumps(
                {
                    "mode": "apply" if options["apply"] else "preview",
                    "scanned_by_category": dict(scanned),
                    "exact_ready_by_category": dict(exact_ready),
                    "source_option_ready_by_category": dict(scoped_ready),
                    "exact_candidate_keys": len(exact_keys),
                    "source_option_groups_by_category": dict(scoped_groups),
                    "blocked": dict(blocked),
                    "linked": RetailerVariant.objects.filter(
                        pk__in=[*exact_ids, *scoped_ids], product__isnull=False
                    ).count()
                    if options["apply"]
                    else 0,
                    "outcomes": dict(outcomes),
                },
                ensure_ascii=False,
            )
        )
