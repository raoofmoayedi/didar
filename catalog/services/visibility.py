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


def scoped_offer_origins():
    """Active real sellers and enabled source IDs, read once per request."""
    scope = _request_visibility.get()
    if scope is None:
        return None
    from catalog.models import Source, Store

    key = ("origins", settings.CATALOG_DEMO_ENABLED)
    if key not in scope:
        sellers = _inline_ids(
            tuple(Store.objects.filter(live_data(), is_active=True).values_list("pk", flat=True))
        )
        if sellers is None:
            scope[key] = None
        else:
            sources = _inline_ids(
                tuple(
                    Source.objects.filter(enabled=True, store_id__in=sellers).values_list(
                        "pk", flat=True
                    )
                )
            )
            scope[key] = (sellers, sources) if sources is not None else None
    return scope[key]


def public_offer_origin_scope(prefix=""):
    origins = scoped_offer_origins()
    if origins is not None:
        sellers, sources = origins
        return Q(
            **{
                f"{prefix}seller_id__in": sellers,
                f"{prefix}variant__page__source_id__in": sources,
            }
        )
    return live_data(f"{prefix}seller__", f"{prefix}variant__page__source__store__") & Q(
        **{
            f"{prefix}seller__is_active": True,
            f"{prefix}variant__page__source__enabled": True,
            f"{prefix}variant__page__source__store__is_active": True,
        }
    )


def scoped_compatible_variants(product_ids, *, visible_categories=False):
    """Certify selected variants with simple SQL, before joining their offers.

    Keep the identical database regex/explicit replica policy. Test canonical
    claims on just the chosen products, then compare the variants and their
    page titles against that set instead of repeating the compound predicate
    across a large, many-join Offer query.
    """
    origins = scoped_offer_origins()
    product_ids = _inline_ids(tuple(product_ids))
    if origins is None or product_ids is None:
        return None
    if not product_ids:
        return ()
    from catalog.models import BaseProduct, SourceVariant

    replicas = tuple(
        BaseProduct.objects.filter(replica_entity(""), pk__in=product_ids).values_list(
            "pk", flat=True
        )
    )
    variant_claim = replica_entity("") | Q(page__title__iregex=REPLICA_PATTERN)
    product_claim = Q(product_id__in=replicas)
    variants = SourceVariant.objects.filter(
        (variant_claim & product_claim) | (~variant_claim & ~product_claim),
        product_id__in=product_ids,
        is_current=True,
        page__source_id__in=origins[1],
    )
    if visible_categories:
        variants = variants.filter(catalog_categories("category__"))
    return _inline_ids(tuple(variants.order_by().values_list("pk", "product_id")))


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
            "phone": settings.CATALOG_PHONE_MIN_PRICE_TOMAN,
            "audio": settings.CATALOG_AUDIO_MIN_PRICE_TOMAN,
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
        public_offer_origin_scope(),
        compatible_authenticity(),
        variant__product__isnull=False,
        variant__is_current=True,
        price_toman__gt=0,
        last_seen_at__lte=now + timedelta(minutes=5),
    )


def _request_floor_ids(scope, floors):
    from catalog.models import BaseProduct, Offer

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
            mapped = scoped_compatible_variants(candidates)
            if mapped is None:
                prices = (
                    _floor_offers(scope["now"])
                    .filter(variant__product_id__in=candidates)
                    .order_by()
                    .values("variant__product_id")
                    .annotate(lowest=Min("price_toman"))
                    .values_list("variant__product_id", "lowest")
                )
            else:
                by_variant = dict(mapped)
                minimum = {}
                for variant_id, price in (
                    Offer.objects.filter(
                        variant_id__in=by_variant,
                        variant__is_current=True,
                        seller_id__in=scoped_offer_origins()[0],
                        price_toman__gt=0,
                        last_seen_at__lte=scope["now"] + timedelta(minutes=5),
                    )
                    .order_by()
                    .values("variant_id")
                    .annotate(lowest=Min("price_toman"))
                    .values_list("variant_id", "lowest")
                ):
                    product_id = by_variant[variant_id]
                    minimum[product_id] = min(price, minimum.get(product_id, price))
                prices = minimum.items()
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
            public_offer_origin_scope(),
            variant__product__isnull=False,
            variant__is_current=True,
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
