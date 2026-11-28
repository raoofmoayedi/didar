"""Inspect how much of the current live catalog has an exact, corroborated identity."""

import json
from collections import Counter, defaultdict

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Exists, OuterRef

from catalog.exact_identity import EXACT_CONTRACT
from catalog.models import BaseProduct, ReviewTask, SourceVariant
from matching.evidence import evidence_snapshot_for_variant, selected_scope_gaps
from matching.exact_catalog import (
    PUBLIC_ADAPTERS,
    _catalog_candidates,
    _source_proof,
    exact_identity_for,
)
from matching.features import entity
from matching.services import _validate_cluster, _validate_pair


def _coverage_counts():
    return dict.fromkeys(
        (
            "scanned",
            "complete_identity",
            "source_evidence_verified",
            "already_linked",
            "linked_requiring_review",
        ),
        0,
    )


def _evidence_gaps(variant):
    if variant.page.source.adapter not in PUBLIC_ADAPTERS:
        return ["unsupported_adapter"]
    linked = evidence_snapshot_for_variant(variant)
    if linked["status"] != "linked":
        return [f"snapshot_{linked['status']}"]
    return selected_scope_gaps(variant, linked["item"]) or ["identity_evidence_not_certified"]


def _pending_blocker(variant, identity, proof):
    if variant.human_verified:
        return "human_verified_preserved"
    if variant.audit_deferred:
        return "deferred_preserved"
    if variant.status not in {"unmatched", "review"}:
        return "status_not_pending"
    if not identity.eligible:
        return "exact_identity_incomplete"
    if entity(variant)["attributes"].get("authenticity") == "replica":
        return "replica_requires_review"
    if proof is None:
        return "exact_source_evidence_missing"
    return None


def _group_preview(members):
    """Evaluate sampled peer groups without altering memberships or creating rows."""
    first, identity, _ = members[0]
    stores = {variant.page.source.store_id for variant, _, _ in members}
    trusted = any(proof["trusted_source"] for _, _, proof in members)
    candidates = _catalog_candidates(first, identity)
    candidate_ids = [product.pk for product in candidates]
    if len(candidates) > 1 or any(
        product.identity_key != identity.key
        or product.attributes.get("identity_contract") != EXACT_CONTRACT
        for product in candidates
    ):
        return "exact_canonical_reverification", candidate_ids

    existing = (
        BaseProduct.objects.filter(identity_key=identity.key).select_related("category").first()
    )
    if existing is None and candidates:
        return "exact_canonical_reverification", candidate_ids
    if existing is None and len(stores) < 2 and not trusted:
        return "exact_peer_required", candidate_ids

    if existing is not None:
        existing_members = list(
            existing.variants.filter(is_current=True).select_related(
                "category", "page__source__store"
            )
        )
        if (
            not existing.is_active
            or existing.is_demo
            or existing.attributes.get("identity_contract") != EXACT_CONTRACT
            or exact_identity_for(existing).key != identity.key
            or any(exact_identity_for(row).key != identity.key for row in existing_members)
        ):
            return "exact_canonical_conflict", [existing.pk]
        product = existing
    else:
        existing_members = []
        product = BaseProduct(
            category=first.category,
            title=first.title[:255],
            brand=identity.brand,
            model=identity.model,
            attributes={
                key: value
                for key, value in identity.attributes.items()
                if key not in {"source_identity", "color", "warranty", "condition", "shipping"}
            },
            identity_key=identity.key,
        )

    try:
        for variant, _, _ in members:
            _validate_pair(variant, product, cluster=False)
        _validate_cluster([product, *existing_members, *(variant for variant, _, _ in members)])
    except (TypeError, ValueError, ValidationError):
        return "exact_pair_validation_failed", [existing.pk] if existing else []
    return (
        "would_attach" if existing else "would_create",
        [existing.pk] if existing else [],
    )


class Command(BaseCommand):
    help = "Read-only exact identity audit; does not call models or change memberships."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=5000)
        parser.add_argument("--category")
        parser.add_argument("--example-limit", type=int, default=20)

    def handle(self, *args, **options):
        if options["limit"] < 1:
            raise CommandError("limit must be positive")
        if not 0 <= options["example_limit"] <= 100:
            raise CommandError("example-limit must be between 0 and 100")
        variants = (
            SourceVariant.objects.filter(
                is_current=True,
                page__source__enabled=True,
                page__source__store__is_active=True,
                page__source__store__is_demo=False,
            )
            .select_related("category", "page__source__store", "product__category")
            .annotate(
                audit_deferred=Exists(
                    ReviewTask.objects.filter(variant_id=OuterRef("pk"), status="deferred")
                )
            )
            .order_by("pk")
        )
        if options["category"]:
            variants = variants.filter(category__slug=options["category"])
        total = variants.count()
        counts = _coverage_counts()
        by_category = defaultdict(_coverage_counts)
        by_source = defaultdict(_coverage_counts)
        missing, results = Counter(), defaultdict(set)
        evidence_gaps, preview_outcomes = Counter(), Counter()
        pending_groups = defaultdict(list)
        mismatched_examples = []
        blocker_examples = []
        for variant in variants[: options["limit"]].iterator(chunk_size=200):
            coverage = (
                counts,
                by_category[variant.category.slug],
                by_source[variant.page.source.key],
            )
            for row in coverage:
                row["scanned"] += 1
            identity = exact_identity_for(variant)
            proof = None
            if identity.eligible:
                for row in coverage:
                    row["complete_identity"] += 1
                proof = _source_proof(variant)
                if proof:
                    for row in coverage:
                        row["source_evidence_verified"] += 1
                    results[identity.key].add(variant.page.source.store_id)
                else:
                    evidence_gaps.update(
                        f"{variant.category.slug}.{gap}" for gap in _evidence_gaps(variant)
                    )
            else:
                for field in (*identity.missing, *identity.errors):
                    missing[f"{variant.category.slug}.{field}"] += 1
            if variant.product_id:
                for row in coverage:
                    row["already_linked"] += 1
                canonical = exact_identity_for(variant.product)
                if (
                    not identity.eligible
                    or not proof
                    or variant.product.attributes.get("identity_contract") != EXACT_CONTRACT
                    or identity.key != canonical.key
                    or canonical.key != variant.product.identity_key
                ):
                    for row in coverage:
                        row["linked_requiring_review"] += 1
                    if len(mismatched_examples) < options["example_limit"]:
                        mismatched_examples.append(variant.pk)
                    preview_outcomes["linked_requiring_review"] += 1
                else:
                    preview_outcomes["linked_identity_verified"] += 1
                continue

            blocker = _pending_blocker(variant, identity, proof)
            if blocker is None:
                pending_groups[identity.key].append((variant, identity, proof))
            else:
                preview_outcomes[blocker] += 1
                if len(blocker_examples) < options["example_limit"]:
                    blocker_examples.append(
                        {
                            "variant_id": variant.pk,
                            "source": variant.page.source.key,
                            "category": variant.category.slug,
                            "brand": identity.brand,
                            "model": identity.model,
                            "reason": blocker,
                            "missing": list(identity.missing),
                            "errors": list(identity.errors),
                        }
                    )

        group_outcomes, group_examples = Counter(), []
        for key, members in pending_groups.items():
            outcome, canonical_ids = _group_preview(members)
            group_outcomes[outcome] += 1
            preview_outcomes[outcome] += len(members)
            variant, identity, _ = members[0]
            group_examples.append(
                {
                    "exact_key": key,
                    "category": variant.category.slug,
                    "brand": identity.brand,
                    "model": identity.model,
                    "variant_count": len(members),
                    "variant_ids": [row.pk for row, _, _ in members[: options["example_limit"]]],
                    "independent_store_count": len(
                        {row.page.source.store_id for row, _, _ in members}
                    ),
                    "source_keys": sorted({row.page.source.key for row, _, _ in members}),
                    "outcome": outcome,
                    "canonical_candidate_ids": canonical_ids,
                }
            )
        group_examples.sort(
            key=lambda group: (
                group["outcome"] not in {"would_create", "would_attach"},
                -group["independent_store_count"],
                -group["variant_count"],
                group["variant_ids"],
            )
        )
        data = {
            "total_current": total,
            **dict(counts),
            "scope": {
                "category": options["category"],
                "limit": options["limit"],
                "all_current_in_scope_scanned": counts["scanned"] == total,
            },
            "by_category": dict(sorted(by_category.items())),
            "by_source": dict(sorted(by_source.items())),
            "complete_independent_groups": sum(len(stores) >= 2 for stores in results.values()),
            "missing_or_invalid_fields": dict(missing.most_common(40)),
            "source_evidence_gaps": dict(evidence_gaps.most_common(40)),
            "linked_requiring_review_examples": mismatched_examples,
            "matching_preview": {
                "variants_by_outcome": dict(preview_outcomes),
                "groups_by_outcome": dict(group_outcomes),
                "candidate_group_count": len(pending_groups),
                "candidate_group_examples": group_examples[: options["example_limit"]],
                "blocked_variant_examples": blocker_examples,
            },
        }
        self.stdout.write(json.dumps(data, ensure_ascii=False, indent=2))
