"""Read-only operator candidate discovery; ranking is not a match probability.

Automatic matching has its own retrieval policy. Manual search deliberately uses
the entire eligible category, and recommendations retain only their visible top
rows in memory while inspecting that same scope. Neither grants merge authority.
"""

import heapq
import re

from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Q

from catalog.comparison_identity import (
    catalog_identity,
    comparison_conflicts,
    is_comparison_catalog,
)
from catalog.models import CatalogProduct
from catalog.profiles import normalize_brand, normalize_text
from catalog.services.visibility import live_data
from matching.features import hard_conflicts, missing, pair_features

RANKING_LABEL = "امتیاز شباهت برای مرتب‌سازی؛ احتمال یا اطمینان تطبیق نیست"


def candidate_products(variant):
    """The complete active category in the variant's live/demo partition."""
    return (
        CatalogProduct.objects.filter(
            live_data(),
            category_id=variant.category_id,
            is_active=True,
            is_demo=variant.page.source.store.is_demo,
        )
        .select_related("category")
        .defer("description")
        .order_by("pk")
    )


def candidate_row(variant, product):
    """Explain pair barriers without bypassing the service's cluster validation."""
    result = {
        "product": product,
        "ranking_score": None,
        "ranking_label": RANKING_LABEL,
        "conflicts": [],
        "missing_source": [],
        "missing_product": [],
        "pair_compatible": False,
        "invalid_data": False,
    }
    try:
        result["conflicts"] = hard_conflicts(variant, product)
        result["missing_source"] = missing(variant)
        result["missing_product"] = missing(product)
        if is_comparison_catalog(product) and variant.category_id == product.category_id:
            source, target = catalog_identity(product, variant), catalog_identity(product)
            result["missing_source"] = [*source.missing, *source.errors]
            result["missing_product"] = [*target.missing, *target.errors]
            result["conflicts"] = sorted(
                (set(result["conflicts"]) & {"brand", "model"})
                | set(comparison_conflicts(target.category, source.attributes, target.attributes))
            )
            if source.key != target.key or target.key != product.identity_key:
                result["conflicts"].append("exact_identity")
        features = pair_features(variant, product)
        result["ranking_score"] = round(
            5 * features[2]
            + 2 * features[1]
            + features[4]
            + features[5]
            + features[6]
            - 10 * features[7],
            3,
        )
        result["pair_compatible"] = not (
            result["conflicts"] or result["missing_source"] or result["missing_product"]
        )
        if result["pair_compatible"] and is_comparison_catalog(product):
            from matching.services import _validate_pair

            try:
                _validate_pair(variant, product, cluster=False)
            except ValidationError:
                result["pair_compatible"] = False
                result["conflicts"].append("exact_source_evidence")
    except (AttributeError, KeyError, TypeError, ValueError):
        # Keep a malformed legacy candidate visible for diagnosis, never eligible.
        result["invalid_data"] = True
    return result


def _search_pattern(token):
    """Escaped literals with equivalent Persian/Arabic letters and digits."""
    equivalents = {"ی": "[یي]", "ک": "[کك]"}
    for index, digit in enumerate("0123456789"):
        equivalents[digit] = f"[{digit}{'۰۱۲۳۴۵۶۷۸۹'[index]}{'٠١٢٣٤٥٦٧٨٩'[index]}]"
    return "".join(equivalents.get(char, re.escape(char)) for char in token)


def _product_identifier(token):
    """Accept the complete positive BigAutoField range without integer overflow."""
    if not token.isascii() or not token.isdigit():
        return None
    digits = token.lstrip("0") or "0"
    if len(digits) > 19:
        return None
    value = int(digits)
    return value if 1 <= value <= 9223372036854775807 else None


def _search_products(products, query):
    normalized = normalize_text(query)
    if not normalized:
        return products
    if re.fullmatch(r"#[0-9]+", normalized):
        # Huge user-supplied integers must not overflow the database's PK type.
        identifier = _product_identifier(normalized[1:])
        return products.filter(pk=identifier) if identifier is not None else products.none()
    for token in normalized.split():
        pattern = _search_pattern(token)
        condition = Q(title__iregex=pattern) | Q(model__iregex=pattern) | Q(brand__iregex=pattern)
        canonical_brand = normalize_brand(token)
        if canonical_brand != token:
            condition |= Q(brand__iregex=_search_pattern(canonical_brand))
        identifier = _product_identifier(token)
        if identifier is not None:
            condition |= Q(pk=identifier)
        products = products.filter(condition)
    return products


def candidate_page(variant, query="", page=1, per_page=20):
    """Paginate all search results without silently truncating the catalog pool."""
    size = max(1, min(int(per_page), 100))
    products = _search_products(candidate_products(variant), query)
    result = Paginator(products, size).get_page(page)
    result.object_list = [candidate_row(variant, product) for product in result.object_list]
    return result


def ranked_candidates(variant, limit=8):
    """Return a visibly limited recommendation list; there is no hidden pool cap."""
    size = max(0, min(int(limit), 50))
    if size == 0:
        return []
    rows = (
        candidate_row(variant, product)
        for product in candidate_products(variant).iterator(chunk_size=500)
    )
    return heapq.nsmallest(
        size,
        rows,
        key=lambda row: (
            -row["ranking_score"] if row["ranking_score"] is not None else float("inf"),
            row["product"].pk,
        ),
    )
