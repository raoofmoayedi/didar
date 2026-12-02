"""Didar merchandising policy, not a claim of a verified device registration."""

from django.conf import settings
from django.db.models import Q

from catalog.comparison_identity import is_non_iphone_phone
from catalog.profiles import UNKNOWN, normalize_brand


def assumes_registration(category, brand, model):
    return (
        settings.CATALOG_NON_APPLE_REGISTRY_DEFAULT
        and normalize_brand(brand) not in UNKNOWN | {"other", "بدون برند", "سایر"}
        and is_non_iphone_phone(category, brand, model)
    )


def public_registration_filter(value):
    """Use the same default in public filtering without rewriting observations."""
    raw = Q(registration=value)
    if not settings.CATALOG_NON_APPLE_REGISTRY_DEFAULT:
        return raw
    assumed = (
        Q(variant__category__slug="phone")
        & ~Q(variant__brand__in=UNKNOWN | {"apple", "اپل", "other", "بدون برند", "سایر"})
        & ~Q(variant__model__iregex=r"(?:^|[^a-z0-9])(?:iphone|آیفون|ایفون)(?:$|[^a-z0-9])")
        & ~Q(registration__in=("registered", "unregistered"))
    )
    return raw | assumed if value == "registered" else raw & ~assumed
