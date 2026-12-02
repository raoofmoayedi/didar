"""Public catalog policy, independent of activity flags and DEBUG."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta

from django.conf import settings
from django.db import connection
from django.db.models import Min, Q, Subquery
from django.utils import timezone

from catalog.profiles import REPLICA_PATTERN

_request_visibility = ContextVar("public_catalog_visibility", default=None)
MAX_INLINE_PRODUCT_IDS = 10_000


@contextmanager
def public_visibility_scope():
    """Reuse fresh visibility decisions only inside one read-only HTTP request.

    Planning a large joined subquery repeatedly is expensive on PostgreSQL,
    even when the underlying catalog is small. Fetch small membership cohorts
    with separate, simpler queries and use those IDs throughout this response.
    Nothing is shared with another visitor or retained after the request.
    """
    token = _request_visibility.set({"now": timezone.now()})
    try:
        yield
    finally:
        _request_visibility.reset(token)


def _inline_ids(ids):
    # Bound the SQL parameter list for both PostgreSQL and SQLite. Large
    # catalogs fall back to the original database subquery.
    backend_limit = connection.features.max_query_params
    limit = (
        min(MAX_INLINE_PRODUCT_IDS, backend_limit // 2) if backend_limit else MAX_INLINE_PRODUCT_IDS
    )
    return ids if len(ids) <= limit else None


def live_data(*prefixes):
    """Exclude synthetic entities unless an explicit local demo was requested."""
    if settings.CATALOG_DEMO_ENABLED:
        return Q()
    return Q(**{f"{prefix}is_demo": False for prefix in (prefixes or ("",))})


def catalog_categories(prefix=""):
    hidden = []
    if not settings.CATALOG_CLOTHING_ENABLED:
        hidden.append("clothing")
    if not settings.CATALOG_NETWORK_ENABLED:
        hidden.append("network")
    if not settings.CATALOG_CAMERA_ENABLED:
        hidden.append("camera")
    return ~Q(**{f"{prefix}slug__in": hidden}) if hidden else Q()


def category_price_floors():
    return {
        slug: minimum
        for slug, minimum in {
            "watch": settings.CATALOG_WATCH_MIN_PRICE_TOMAN,
            "console": settings.CATALOG_CONSOLE_MIN_PRICE_TOMAN,
        }.items()
        if minimum
    }


def public_offer_price_scope(prefix=""):
    """Apply the same category price floors to every public offer route."""
    scope = Q()
    for slug, minimum in category_price_floors().items():
        scope &= ~Q(**{f"{prefix}variant__category__slug": slug}) | Q(
            **{f"{prefix}price_toman__gte": minimum}
        )
    return scope


def _floor_offers(now):
    from catalog.models import Offer

    return Offer.objects.filter(
        live_data("seller__", "variant__page__source__store__"),
        compatible_authenticity(),
        variant__product__isnull=False,
        variant__is_current=True,
        variant__page__source__enabled=True,
        variant__page__source__store__is_active=True,
        seller__is_active=True,
        price_toman__gt=0,
        last_seen_at__lte=now + timedelta(minutes=5),
    )


def _request_floor_ids(scope, floors):
    from catalog.models import BaseProduct

    key = ("floors", tuple(sorted(floors.items())), settings.CATALOG_DEMO_ENABLED)
    if key not in scope:
        # Find the small set of restricted products before joining prices.
        # This avoids repeated category joins and nested aggregate subplans.
        candidates = dict(
            BaseProduct.objects.filter(category__slug__in=floors)
            .order_by()
            .values_list("pk", "category__slug")
        )
        if _inline_ids(tuple(candidates)) is None:
            scope[key] = None
        elif not candidates:
            scope[key] = ()
        else:
            prices = (
                _floor_offers(scope["now"])
                .filter(variant__product_id__in=candidates)
                .order_by()
                .values("variant__product_id")
                .annotate(lowest=Min("price_toman"))
                .values_list("variant__product_id", "lowest")
            )
            scope[key] = _inline_ids(
                tuple(pk for pk, lowest in prices if lowest >= floors[candidates[pk]])
            )
    return scope[key]


def live_products(prefix="", *, apply_price_floor=True):
    visible = live_data(prefix) & catalog_categories(f"{prefix}category__")
    floors = category_price_floors()
    if not floors or not apply_price_floor:
        return visible
    scope = _request_visibility.get()
    if scope is not None:
        qualified = _request_floor_ids(scope, floors)
        if qualified is not None:
            return visible & (
                ~Q(**{f"{prefix}category__slug__in": floors}) | Q(**{f"{prefix}pk__in": qualified})
            )

    # A merged item is not an expensive product merely because we hid its
    # cheapest merchant. Check its complete current public price cohort first.
    prices = _floor_offers(scope["now"] if scope is not None else timezone.now()).filter(
        variant__product__category__slug__in=floors
    )
    # Aggregate all restricted categories once rather than scanning price rows for
    # every product/offer in the outer catalog query.
    qualifies = Q()
    for slug, minimum in floors.items():
        qualifies |= Q(variant__product__category__slug=slug, lowest__gte=minimum)
    qualifying = (
        prices.order_by()
        .values("variant__product_id", "variant__product__category__slug")
        .annotate(lowest=Min("price_toman"))
        .filter(qualifies)
        .values("variant__product_id")
    )
    return visible & (
        ~Q(**{f"{prefix}category__slug__in": floors})
        | Q(**{f"{prefix}pk__in": Subquery(qualifying)})
    )


def live_offers(prefix="", *, apply_price_floor=True):
    return (
        live_data(
            f"{prefix}seller__",
            f"{prefix}variant__page__source__store__",
        )
        & live_products(f"{prefix}variant__product__", apply_price_floor=apply_price_floor)
        & catalog_categories(f"{prefix}variant__category__")
        & (public_offer_price_scope(prefix) if apply_price_floor else Q())
    )


def _priced_products(now):
    from catalog.models import Offer

    return (
        Offer.objects.filter(
            live_data("seller__", "variant__page__source__store__"),
            variant__product__isnull=False,
            variant__is_current=True,
            variant__page__source__enabled=True,
            variant__page__source__store__is_active=True,
            seller__is_active=True,
            price_toman__gt=0,
            last_seen_at__lte=now + timedelta(minutes=5),
        )
        .order_by()
        .values("variant__product_id")
        .distinct()
    )


def public_catalog_products():
    """Price-bearing candidates only; retain historical identities internally."""
    visible = live_products()
    if not settings.CATALOG_HIDE_UNPRICED:
        return visible
    scope = _request_visibility.get()
    priced = _priced_products(scope["now"] if scope is not None else timezone.now())
    if scope is not None:
        key = ("priced", settings.CATALOG_DEMO_ENABLED)
        if key not in scope:
            scope[key] = _inline_ids(tuple(priced.values_list("variant__product_id", flat=True)))
        if scope[key] is not None:
            return visible & Q(pk__in=scope[key])
    return visible & Q(pk__in=Subquery(priced))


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
