"""Read-only catalog readiness and bounded priorities for evidence collection.

Cross-store groups are review candidates, never approval or product membership.
Unknown package data remains unknown; the matching contract is not weakened.
"""

import json
from collections import Counter, defaultdict

from django.utils import timezone

from catalog.models import CatalogProduct, RetailerVariant, ReviewTask
from catalog.profiles import PROFILES, missing_identity
from catalog.services.observed_pricing import observed_price_quotes
from catalog.services.pricing import price_summaries
from matching.features import entity


def catalog_readiness(*, category="", limit=10):
    if category and category not in PROFILES:
        raise ValueError("Unknown category")
    if not 1 <= limit <= 50:
        raise ValueError("limit must be between 1 and 50")
    variants = RetailerVariant.objects.filter(
        is_current=True,
        page__source__enabled=True,
        page__source__store__is_active=True,
        page__source__store__is_demo=False,
    ).select_related("category", "page__source__store")
    products = CatalogProduct.objects.filter(is_active=True, is_demo=False).select_related("category")
    if category:
        variants = variants.filter(category__slug=category)
        products = products.filter(category__slug=category)
    variants, products = list(variants.order_by("pk")), list(products)
    fields, combinations, groups = Counter(), Counter(), defaultdict(list)
    source_counts = {}
    for variant in variants:
        source = variant.page.source
        row = source_counts.setdefault(
            source.pk,
            {
                "source": source.key,
                "variants": 0,
                "linked": 0,
                "complete_identity": 0,
                "missing_fields": Counter(),
            },
        )
        row["variants"] += 1
        row["linked"] += int(variant.product_id is not None)
        try:
            value = entity(variant)
            absent = missing_identity(
                value["category"], value["brand"], value["model"], value["attributes"]
            )
        except (ValueError, TypeError, KeyError):
            absent, value = ["invalid_identity"], None
        fields.update(absent)
        combinations.update([",".join(sorted(absent)) or "complete"])
        row["missing_fields"].update(absent)
        row["complete_identity"] += int(not absent)
        if (
            value is None
            or variant.product_id
            or variant.human_verified
            or value["category"] != "phone"
            or set(absent) - {"package"}
            or any(key not in value["attributes"] for key in ("storage_gb", "ram_gb", "network"))
        ):
            continue
        # Exact, explicitly present hardware fields only. No fuzzy aliases or
        # inference from a manufacturer specification can establish equivalence.
        key = json.dumps(
            [
                value["brand"],
                value["model"],
                {
                    key: value["attributes"].get(key)
                    for key in PROFILES["phone"]["identity"]
                    if key != "package"
                },
            ],
            sort_keys=True,
        )
        groups[key].append((variant, absent))

    priorities = []
    for members in groups.values():
        stores = {v.page.source.store_id for v, _ in members}
        if len(stores) < 2:
            continue
        pages = {v.page_id: v for v, _ in members}
        priorities.append(
            {
                "status": "candidate_review_only",
                "brand": members[0][0].brand,
                "model": members[0][0].model,
                "store_count": len(stores),
                "page_count": len(pages),
                "variant_count": len(members),
                "missing_fields": sorted({key for _, absent in members for key in absent}),
                "pages": [
                    {
                        "page_id": v.page_id,
                        "variant_id": v.pk,
                        "store": v.page.source.store.name,
                        "url": v.page.url,
                    }
                    for v in sorted(pages.values(), key=lambda v: v.page_id)
                ],
            }
        )
    priorities.sort(key=lambda g: (-g["store_count"], -g["variant_count"], g["model"]))
    summaries = price_summaries(products)
    observed = observed_price_quotes(products)
    return {
        "checked_at": timezone.now().isoformat(),
        "category": category or "all",
        "products": len(products),
        "current_variants": len(variants),
        "linked_variants": sum(v.product_id is not None for v in variants),
        "pending_reviews": ReviewTask.objects.filter(
            variant_id__in=[v.pk for v in variants], status="pending"
        ).count(),
        "missing_fields": dict(fields),
        "identity_combinations": dict(combinations),
        "observed_priced_products": sum(bool(offers) for offers in observed.values()),
        "fresh_observed_products": sum(
            any(o.is_fresh for o in offers) for offers in observed.values()
        ),
        "qualified_priced_products": len(summaries),
        "comparable_products": sum(s["site_count"] >= 2 for s in summaries.values()),
        "sources": list(source_counts.values()),
        "candidate_group_count": len(priorities),
        "candidate_groups": priorities[:limit],
        "candidate_groups_are_confirmed_matches": False,
    }
