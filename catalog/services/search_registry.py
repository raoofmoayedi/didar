"""Compact searchable specification schema, compiled from canonical catalog contracts."""

import json
import math
import tempfile
from functools import lru_cache
from pathlib import Path

from django.conf import settings

from catalog.profiles import (
    EXACT_FIELDS,
    LABELS,
    NUMERIC,
    PROFILES,
    UNKNOWN,
    normalize_attributes,
    normalize_text,
)

# Order/identity evidence and structured internal data are not customer specs.
_INTERNAL = {
    "part_number",
    "gtin",
    "article_number",
    "style_code",
    "package_signature",
    "revision",
    "package",
    "region",
    "authenticity",
    "registration",
    "activation",
    "pack_count",
    "measurements",
    "size_range",
    "age_range",
    "size_system",
}
COMMON_FIELDS = ("category", "brand", "color", "in_stock")
BOOLEAN_FIELDS = frozenset({"anc", "copy_playable"})
# Additional technical fields are not identity discriminators.
_TECHNICAL_SUPPLEMENTS = {
    "phone": {"screen_inches", "main_camera_mp", "front_camera_mp", "battery_mah"},
    "tablet": {"main_camera_mp", "front_camera_mp", "battery_mah"},
}
SPEC_FIELDS = tuple(sorted(set(LABELS) - _INTERNAL))
NUMERIC_SPEC_FIELDS = tuple(sorted(set(SPEC_FIELDS) & NUMERIC))
UNITS = {
    "gb": "GB",
    "hz": "Hz",
    "mm": "mm",
    "inches": "inch",
    "mp": "MP",
    "mah": "mAh",
    "count": "count",
}
REGISTRY_FILE = "search-field-registry.json"


def _visible_categories():
    return tuple(
        category
        for category in PROFILES
        if not (category == "network" and not settings.CATALOG_NETWORK_ENABLED)
        and not (category == "clothing" and not settings.CATALOG_CLOTHING_ENABLED)
        and not (category == "camera" and not settings.CATALOG_CAMERA_ENABLED)
    )


def _declared(category):
    return (set(EXACT_FIELDS[category]) | _TECHNICAL_SUPPLEMENTS.get(category, set())) & set(
        SPEC_FIELDS
    )


@lru_cache(maxsize=4)
def _load_observed(path, signature):
    if not signature:
        return {}
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        return {
            category: set(fields) & set(SPEC_FIELDS)
            for category, fields in value.items()
            if category in PROFILES
            and isinstance(fields, list)
            and all(isinstance(field, str) for field in fields)
        }
    except (OSError, ValueError, AttributeError):
        return {}


def search_registry():
    """No catalog read on the request path; the worker refreshes observed keys."""
    path = Path(settings.DATA_DIR) / REGISTRY_FILE
    try:
        signature = path.stat().st_mtime_ns
    except OSError:
        signature = 0
    observed = _load_observed(str(path), signature)
    return {
        category: tuple(sorted(_declared(category) | observed.get(category, set())))
        for category in _visible_categories()
    }


def spec_kind(field):
    return "n" if field in NUMERIC_SPEC_FIELDS else "b" if field in BOOLEAN_FIELDS else "s"


def allowed_fields(registry, category=""):
    selected = [registry[category]] if category in registry else registry.values()
    return COMMON_FIELDS + tuple(sorted({field for fields in selected for field in fields}))


def compact_schema(registry, category=""):
    """Shared labels appear once, rather than repeating long JSON descriptions."""
    selected = {category: registry[category]} if category in registry else registry
    fields = sorted({field for values in selected.values() for field in values})
    return {
        "spec_fields": {
            field: f"{LABELS[field]}|{spec_kind(field)}"
            + (f"|{UNITS.get(field.rsplit('_', 1)[-1], '')}" if spec_kind(field) == "n" else "")
            for field in fields
        },
        "category_fields": {key: " ".join(fields) for key, fields in selected.items()},
    }


def refresh_search_registry(*, force=False):
    """Build the observed-key index outside web requests, using recorded data only."""
    import time

    from catalog.models import CatalogProduct, RetailerVariant

    path = Path(settings.DATA_DIR) / REGISTRY_FILE
    if not force:
        try:
            if time.time() - path.stat().st_mtime < 6 * 3600:
                return False
        except OSError:
            pass
    observed = {category: set() for category in PROFILES}
    products = CatalogProduct.objects.filter(is_active=True)
    variants = RetailerVariant.objects.filter(
        is_current=True, page__source__enabled=True, page__source__store__is_active=True
    )
    if not settings.CATALOG_DEMO_ENABLED:
        products = products.filter(is_demo=False)
        variants = variants.filter(page__source__store__is_demo=False)
    for qs in (products, variants):
        for category, attrs in (
            qs.order_by().values_list("category__slug", "attributes").iterator(chunk_size=500)
        ):
            if category not in observed or not isinstance(attrs, dict):
                continue
            for field in set(attrs) & set(SPEC_FIELDS) - observed[category]:
                value = attrs[field]
                if (
                    not isinstance(value, (str, int, float, bool))
                    or normalize_text(value) in UNKNOWN
                ):
                    continue
                try:
                    normalized = normalize_attributes(category, {field: value}).get(field)
                except ValueError:
                    continue
                if normalized is None or (
                    field in NUMERIC_SPEC_FIELDS
                    and (type(normalized) not in (int, float) or not math.isfinite(normalized))
                ):
                    continue
                observed[category].add(field)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, suffix=".tmp", delete=False, mode="w", encoding="utf-8"
    ) as temp:
        json.dump({k: sorted(v) for k, v in observed.items()}, temp, ensure_ascii=False)
    Path(temp.name).replace(path)
    return True
