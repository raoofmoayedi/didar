"""Public catalog policy, independent of activity flags and DEBUG."""

from datetime import timedelta

from django.conf import settings
from django.db.models import Min, Q, Subquery
from django.utils import timezone

from catalog.profiles import REPLICA_PATTERN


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


def live_products(prefix="", *, apply_price_floor=True):
    visible = live_data(prefix) & catalog_categories(f"{prefix}category__")
    floors = category_price_floors()
    if not floors or not apply_price_floor:
        return visible
    from catalog.models import Offer

    # A merged item is not an expensive product merely because we hid its
    # cheapest merchant. Check its complete current public price cohort first.
    prices = Offer.objects.filter(
        live_data("seller__", "variant__page__source__store__"),
        compatible_authenticity(),
        variant__product__category__slug__in=floors,
        variant__product__isnull=False,
        variant__is_current=True,
        variant__page__source__enabled=True,
        variant__page__source__store__is_active=True,
        seller__is_active=True,
        price_toman__gt=0,
        last_seen_at__lte=timezone.now() + timedelta(minutes=5),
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


def public_catalog_products():
    """Price-bearing candidates only; retain historical identities internally."""
    visible = live_products()
    if not settings.CATALOG_HIDE_UNPRICED:
        return visible
    from catalog.models import Offer

    priced = (
        Offer.objects.filter(
            live_data("seller__", "variant__page__source__store__"),
            variant__product__isnull=False,
            variant__is_current=True,
            variant__page__source__enabled=True,
            variant__page__source__store__is_active=True,
            seller__is_active=True,
            price_toman__gt=0,
            last_seen_at__lte=timezone.now() + timedelta(minutes=5),
        )
        .order_by()
        .values("variant__product_id")
        .distinct()
    )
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
