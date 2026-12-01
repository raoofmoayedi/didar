"""Public catalog policy, independent of activity flags and DEBUG."""

from django.conf import settings
from django.db.models import Q

from catalog.profiles import REPLICA_PATTERN


def live_data(*prefixes):
    """Exclude synthetic entities unless an explicit local demo was requested."""
    if settings.CATALOG_DEMO_ENABLED:
        return Q()
    return Q(**{f"{prefix}is_demo": False for prefix in (prefixes or ("",))})


def catalog_categories(prefix=""):
    if settings.CATALOG_CLOTHING_ENABLED:
        return Q()
    return ~Q(**{f"{prefix}slug": "clothing"})


def live_products(prefix=""):
    return live_data(prefix) & catalog_categories(f"{prefix}category__")


def live_offers(prefix=""):
    return (
        live_data(
            f"{prefix}seller__",
            f"{prefix}variant__page__source__store__",
        )
        & live_products(f"{prefix}variant__product__")
        & catalog_categories(f"{prefix}variant__category__")
    )


def replica_entity(prefix):
    explicit = Q(**{f"{prefix}attributes__has_key": "authenticity"}) & Q(
        **{f"{prefix}attributes__authenticity": "replica"}
    )
    return (
        explicit
        | Q(**{f"{prefix}title__iregex": REPLICA_PATTERN})
        | Q(**{f"{prefix}model__iregex": REPLICA_PATTERN})
    )


def compatible_authenticity(prefix=""):
    """Also protects legacy offers/history not yet reparsed by the new ingestion policy."""
    variant = replica_entity(f"{prefix}variant__") | Q(
        **{f"{prefix}variant__page__title__iregex": REPLICA_PATTERN}
    )
    product = replica_entity(f"{prefix}variant__product__")
    return (variant & product) | (~variant & ~product)
