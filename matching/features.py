"""Deterministic, inspectable pair features shared by training and inference."""

import re
from difflib import SequenceMatcher

from catalog.profiles import (
    identity_conflicts,
    identity_key,
    missing_identity,
    normalize_attributes,
    normalize_brand,
    normalize_text,
)

FEATURE_NAMES = [
    "category_equal",
    "brand_equal",
    "model_equal",
    "model_similarity",
    "title_similarity",
    "title_token_overlap",
    "identity_equal_ratio",
    "identity_conflict_count",
    "missing_count",
    "complete_identity",
]


def entity(value):
    from catalog.profiles import authenticity_attributes

    if isinstance(value, dict):
        result = dict(value)
        result["category"] = result.get("category", "")
    else:
        result = {
            "category": value.category.slug,
            "brand": value.brand,
            "model": value.model,
            "title": value.title,
            "attributes": value.attributes,
        }
    result["brand"] = normalize_brand(result.get("brand", ""))
    result["model"] = normalize_text(result.get("model", ""))
    result["title"] = normalize_text(result.get("title", ""))
    result["attributes"] = normalize_attributes(result["category"], result.get("attributes", {}))
    result["attributes"] = authenticity_attributes(
        result["attributes"], result["title"], result["model"]
    )
    return result


def hard_conflicts(left, right):
    left, right = entity(left), entity(right)
    conflicts = []
    if left["category"] != right["category"]:
        conflicts.append("category")
    for field in ("brand", "model"):
        if left[field] and right[field] and left[field] != right[field]:
            conflicts.append(field)
    if left["category"] == right["category"]:
        conflicts.extend(
            identity_conflicts(left["category"], left["attributes"], right["attributes"])
        )
    return sorted(set(conflicts))


def missing(value):
    value = entity(value)
    return missing_identity(value["category"], value["brand"], value["model"], value["attributes"])


def pair_features(left, right):
    from catalog.profiles import PROFILES

    left, right = entity(left), entity(right)
    keys = PROFILES.get(left["category"], {}).get("identity", [])
    observed = [
        key
        for key in keys
        if left["attributes"].get(key) not in (None, "")
        and right["attributes"].get(key) not in (None, "")
    ]
    equal = sum(left["attributes"][key] == right["attributes"][key] for key in observed)
    lt = set(re.findall(r"\w+", left["title"]))
    rt = set(re.findall(r"\w+", right["title"]))
    absent = len(missing(left)) + len(missing(right))
    conflicts = hard_conflicts(left, right)
    return [
        float(left["category"] == right["category"]),
        float(bool(left["brand"]) and left["brand"] == right["brand"]),
        float(bool(left["model"]) and left["model"] == right["model"]),
        SequenceMatcher(None, left["model"], right["model"]).ratio(),
        SequenceMatcher(None, left["title"], right["title"]).ratio(),
        len(lt & rt) / max(1, len(lt | rt)),
        equal / max(1, len(observed)),
        float(len(conflicts)),
        float(absent),
        float(not absent and not conflicts),
    ]


def retrieve_candidates(variant, limit=25):
    """Rank category candidates by brand/model, identity features and lexical title."""
    from django.db.models import Case, IntegerField, Value, When

    from catalog.models import CatalogProduct

    canonical_brand, canonical_model = normalize_brand(variant.brand), normalize_text(variant.model)
    exact_key = identity_key(
        variant.category.slug, canonical_brand, canonical_model, variant.attributes
    )
    exact = (
        CatalogProduct.objects.filter(
            category_id=variant.category_id, is_active=True, identity_key=exact_key
        )
        .select_related("category")
        .first()
    )
    pool = (
        CatalogProduct.objects.filter(category_id=variant.category_id, is_active=True)
        .annotate(
            retrieval_priority=Case(
                When(brand__iexact=canonical_brand, model__iexact=canonical_model, then=Value(3)),
                When(model__iexact=canonical_model, then=Value(2)),
                When(brand__iexact=canonical_brand, then=Value(1)),
                default=Value(0),
                output_field=IntegerField(),
            )
        )
        .select_related("category")
        .order_by("-retrieval_priority", "pk")[:2000]
    )
    ranked = []
    for product in pool:
        try:
            features = pair_features(variant, product)
        except (ValueError, TypeError):
            continue  # Corrupt legacy canonical data cannot derail all matching.
        score = (
            5 * features[2]
            + 2 * features[1]
            + features[4]
            + features[5]
            + features[6]
            - 10 * features[7]
        )
        ranked.append((score, product.pk, product))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    result = [exact] if exact else []
    result.extend(item[2] for item in ranked if not exact or item[1] != exact.pk)
    return result[: max(0, limit)]
