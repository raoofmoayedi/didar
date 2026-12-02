"""Navigate recorded variants while keeping each price scoped to its own offer."""

from datetime import timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.urls import reverse
from django.utils import timezone

from catalog.colors import normalize_color
from catalog.comparison_identity import is_comparison_catalog, supplementary_fields
from catalog.models import BaseProduct
from catalog.profiles import (
    EXACT_CONTRACT,
    EXACT_FIELDS,
    LABELS,
    PROFILES,
    UNKNOWN,
    normalize_attributes,
    normalize_brand,
    normalize_text,
)
from catalog.services.clothing_groups import clothing_family_key
from catalog.services.observed_pricing import public_observed_offers
from catalog.services.pricing import price_summaries
from catalog.services.visibility import live_data


def _attributes(entity):
    try:
        return normalize_attributes(entity.category.slug, entity.attributes)
    except (TypeError, ValueError):
        return {}


def _same_model(left, right):
    return (
        left.category_id == right.category_id
        and normalize_brand(left.brand) == normalize_brand(right.brand)
        and normalize_text(left.model) == normalize_text(right.model)
    )


def _distinct_fields(entities):
    attributes = [_attributes(entity) for entity in entities]
    category = entities[0].category.slug
    fields = (
        EXACT_FIELDS[category]
        if any(row.get("identity_contract") == EXACT_CONTRACT for row in attributes)
        else PROFILES.get(category, {}).get("identity", ())
    )
    if all(is_comparison_catalog(entity) for entity in entities):
        extras = set.intersection(*(supplementary_fields(category, row) for row in attributes))
        fields = [field for field in fields if field not in extras]
    return [
        key
        for key in fields
        if any(row.get(key) != attributes[0].get(key) for row in attributes[1:])
    ]


def _label(entity, fields):
    attributes = _attributes(entity)
    parts = []
    for key in fields:
        value = attributes.get(key, "نامشخص")
        if key == "storage_gb":
            parts.append(f"حافظه {value} گیگابایت" if value != "نامشخص" else "حافظه نامشخص")
        elif key == "ram_gb":
            parts.append(f"رم {value} گیگابایت" if value != "نامشخص" else "رم نامشخص")
        elif key == "registration":
            parts.append(
                {"registered": "رجیستر شده", "unregistered": "رجیستر نشده"}.get(
                    value, "رجیستری نامشخص"
                )
            )
        elif key == "colorway":
            parts.append(f"رنگ {normalize_color(value) or 'نامشخص'}")
        else:
            parts.append(f"{LABELS.get(key, key)} {value}")
    return " · ".join(parts) or entity.title


def family_variants(product, *, filters=None, explicit_filters=None, valid=True):
    """Only explicit canonical family relationships establish sibling navigation."""
    if (
        not product.family_id
        or normalize_brand(product.brand) in UNKNOWN
        or normalize_text(product.model) in UNKNOWN
    ):
        return []
    if (
        product.family.category_id != product.category_id
        or normalize_brand(product.family.brand) != normalize_brand(product.brand)
        or normalize_text(product.family.model) != normalize_text(product.model)
    ):
        return []
    candidates = list(
        BaseProduct.objects.filter(
            live_data(),
            is_active=True,
            category_id=product.category_id,
            family_id=product.family_id,
            family__category_id=product.category_id,
        )
        .select_related("category")
        .order_by("pk")
    )
    siblings = [candidate for candidate in candidates if _same_model(product, candidate)]
    exact_clothing = (
        product.category.slug == "clothing"
        and product.attributes.get("identity_contract") == EXACT_CONTRACT
    )
    if product.category.slug == "clothing":
        key = clothing_family_key(product)
        siblings = [candidate for candidate in siblings if clothing_family_key(candidate) == key]
    if len(siblings) < 2 or product.pk not in {candidate.pk for candidate in siblings}:
        return []
    if exact_clothing and len(
        {
            (
                normalize_text(sibling.attributes.get("size")),
                normalize_color(sibling.attributes.get("colorway")),
            )
            for sibling in siblings
        }
    ) != len(siblings):
        return []
    fields = _distinct_fields(siblings)
    if exact_clothing:
        fields = [field for field in ("size", "colorway") if field in fields]
    filters = filters or {}
    conditions = {
        key: filters[key] for key in ("color", "condition", "registration") if filters.get(key)
    }
    summary_conditions = {
        key: value for key, value in conditions.items() if not exact_clothing or key != "color"
    }
    summaries = price_summaries(siblings, **summary_conditions) if valid else {}
    query = (
        urlencode({key: value for key, value in conditions.items() if key in explicit_filters})
        if valid and explicit_filters is not None
        else urlencode(conditions)
        if valid
        else ""
    )
    options = []
    for sibling in siblings:
        price = summaries.get(sibling.pk, {}).get("min_price")
        if settings.CATALOG_HIDE_UNPRICED and price is None:
            continue
        url = reverse("product", args=[sibling.pk])
        sibling_query = query
        if valid and exact_clothing:
            selection = {
                key: value
                for key, value in summary_conditions.items()
                if explicit_filters is None or key in explicit_filters
            }
            selection["color"] = normalize_color(sibling.attributes.get("colorway"))
            sibling_query = urlencode(selection)
        options.append(
            {
                "id": sibling.pk,
                "label": _label(sibling, fields),
                "url": url + (f"?{sibling_query}" if sibling_query else ""),
                "price": price,
                "selected": sibling.pk == product.pk,
                "stock_label": "" if price is not None else "قیمت قابل مقایسه در دسترس نیست",
            }
        )
    return options


def source_variant_options(offer):
    """Expose other observed options from the same merchant page, independently."""
    variant = offer.variant
    if variant.category.slug == "clothing":
        return []
    candidates = list(
        public_observed_offers()
        .filter(
            variant__page_id=variant.page_id,
            seller_id=offer.seller_id,
            merchant_name=offer.merchant_name,
        )
        .order_by("pk")
    )
    siblings = [row for row in candidates if _same_model(variant, row.variant)]
    if len(siblings) < 2:
        return []
    fields = _distinct_fields([row.variant for row in siblings])
    oldest = timezone.now() - timedelta(hours=settings.PRICE_MAX_AGE_HOURS)
    options = []
    for row in siblings:
        buyable = (
            row.last_seen_at >= oldest
            and row.availability == "in_stock"
            and row.price_kind == "cash"
        )
        parts = [_label(row.variant, fields)] if fields else []
        if normalize_color(row.color):
            parts.append(normalize_color(row.color))
        if row.public_registration != "not_applicable":
            parts.append(
                {"registered": "رجیسترشده", "unregistered": "رجیسترنشده"}.get(
                    row.public_registration, "رجیستری نامشخص"
                )
                + (" (پیش‌فرض)" if row.registration_assumed else "")
            )
        if row.condition != "new":
            parts.append(
                {"used": "کارکرده", "refurbished": "بازسازی‌شده"}.get(row.condition, "وضعیت نامشخص")
            )
        if row.warranty:
            parts.append(row.warranty)
        stock_label = ""
        if not buyable:
            if row.last_seen_at < oldest:
                stock_label = "قیمت نیاز به به‌روزرسانی دارد"
            elif row.availability == "out_of_stock":
                stock_label = "ناموجود"
            elif row.availability != "in_stock":
                stock_label = "موجودی نامشخص"
            else:
                stock_label = "قیمت نقدی اعلام نشده"
        options.append(
            {
                "id": row.pk,
                "label": " · ".join(parts) or row.variant.title,
                "url": reverse("offer", args=[row.pk]),
                "price": row.price_toman if buyable else None,
                "selected": row.pk == offer.pk,
                "stock_label": stock_label,
            }
        )
    if settings.CATALOG_HIDE_UNPRICED:
        options = [option for option in options if option["price"] is not None]
    return options if len({option["label"] for option in options}) > 1 else []
