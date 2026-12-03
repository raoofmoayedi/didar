import hashlib
import json
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from itertools import groupby
from operator import itemgetter
from statistics import median

from django.conf import settings
from django.core.cache.backends.locmem import LocMemCache
from django.db.models import Case, CharField, Count, F, Max, Min, Q, Value, When, Window
from django.db.models.functions import Cast, Concat, RowNumber
from django.utils import timezone

from catalog.colors import color_matches, filter_color, normalize_color
from catalog.comparison_identity import NON_IPHONE_PHONE_COMPARISON_CONTRACT, is_non_iphone_phone
from catalog.condition import public_condition, public_condition_filter
from catalog.models import BaseProduct, Offer, PriceObservation, SourceVariant
from catalog.profiles import REPLICA_PATTERN, normalize_text
from catalog.registration import assumes_registration, public_registration_filter
from catalog.services.visibility import (
    compatible_authenticity,
    live_offers,
    public_offer_price_scope,
    replica_entity,
)


def requires_registration(product, *, category_slug=None):
    category_slug = category_slug or product.category.slug
    optional_phone_registration = product.attributes.get(
        "comparison_contract"
    ) == NON_IPHONE_PHONE_COMPARISON_CONTRACT and is_non_iphone_phone(
        category_slug, product.brand, product.model
    )
    return (
        category_slug == "phone"
        and not optional_phone_registration
        and not assumes_registration(category_slug, product.brand, product.model)
    ) or (
        category_slug == "tablet"
        and normalize_text(product.attributes.get("connectivity"))
        not in {"wifi", "wi-fi", "wi fi", "wifi only", "وای فای"}
    )


def exact_registration(product):
    """Respect registration requirements recorded by a canonical product's policy."""
    attrs = product.attributes if isinstance(product.attributes, dict) else {}
    if attrs.get("identity_contract") == "exact-v2" and requires_registration(product):
        value = normalize_text(attrs.get("registration"))
        if value in {"registered", "unregistered"}:
            return value
    return ""


def _exact_member_offers(offers, products, *, member_ids=None):
    """Defend strict catalogs against a stale or inconsistent membership."""
    exact = {
        p.pk: p
        for p in products
        if isinstance(p.attributes, dict) and p.attributes.get("identity_contract") == "exact-v2"
    }
    if not exact:
        return offers
    valid_ids = _exact_member_ids(exact, current_only=True) if member_ids is None else member_ids
    allowed = ~Q(variant__product_id__in=list(exact)) | Q(variant_id__in=valid_ids)
    for scope in ("registered", "unregistered"):
        scoped_ids = [p.pk for p in exact.values() if exact_registration(p) == scope]
        if scoped_ids:
            allowed &= ~Q(variant__product_id__in=scoped_ids) | Q(registration=scope)
    exact_clothing = {
        p.pk: p.attributes.get("colorway") for p in exact.values() if p.category.slug == "clothing"
    }
    if exact_clothing:
        valid_color_offers = [
            pk
            for pk, product_id, color in offers.filter(
                variant__product_id__in=exact_clothing
            ).values_list("pk", "variant__product_id", "color")
            if color_matches(color, exact_clothing[product_id])
        ]
        allowed &= ~Q(variant__product_id__in=exact_clothing) | Q(pk__in=valid_color_offers)
    return offers.filter(allowed)


_membership_cache = LocMemCache(
    "catalog-validated-memberships", {"TIMEOUT": None, "OPTIONS": {"MAX_ENTRIES": 4096}}
)


def member_evidence(variant):
    return (
        variant.product_id,
        variant.page_id,
        variant.category_id,
        variant.category.slug,
        variant.brand,
        variant.model,
        variant.title,
        variant.attributes,
    )


def _membership_key(product, variants):
    # Only identity evidence is cached. Prices, availability and timestamps
    # are read from the database for every request.
    evidence = (
        product.pk,
        product.category_id,
        product.category.slug,
        product.brand,
        product.model,
        product.title,
        product.identity_key,
        product.attributes,
        [(variant.pk, member_evidence(variant)) for variant in variants],
    )
    return hashlib.sha256(
        json.dumps(evidence, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _validated_members(products, *, current_only):
    from catalog.comparison_identity import compatible_member_ids

    if not products:
        return {}
    variants = (
        SourceVariant.objects.filter(product_id__in=products)
        .select_related("category")
        .only("pk", "product_id", "page_id", "category__slug", "brand", "model", "title", "attributes")
    )
    if current_only:
        variants = variants.filter(is_current=True)
    members = defaultdict(list)
    for variant in variants.order_by("product_id", "pk"):
        members[variant.product_id].append(variant)
    validated = {}
    for product_id, rows in members.items():
        product = products[product_id]
        try:
            key = _membership_key(product, rows)
        except (TypeError, ValueError):
            key = None
        ids = _membership_cache.get(key) if key is not None else None
        if ids is None:
            ids = set(compatible_member_ids(product, rows))
            if key is not None:
                _membership_cache.set(key, ids)
        validated.update(
            {variant.pk: member_evidence(variant) for variant in rows if variant.pk in ids}
        )
    return validated


def _exact_member_ids(products, *, current_only):
    return list(_validated_members(products, current_only=current_only))


def current_exact_members(products):
    """Return validated member evidence for a single catalog read."""
    exact = {
        product.pk: product
        for product in products
        if product.attributes.get("identity_contract") == "exact-v2"
    }
    return _validated_members(exact, current_only=True)


def merchant_key():
    return Concat(
        Cast("seller_id", CharField()),
        Value(":"),
        Case(When(merchant_name="", then=F("seller__name")), default=F("merchant_name")),
    )


def _filters(product, color="", condition="new", registration=None):
    scope = exact_registration(product)
    return {
        "color": normalize_color(color),
        "condition": normalize_text(condition) or "unknown",
        "registration": scope
        if registration == "any"
        else (
            normalize_text(registration)
            or scope
            or ("registered" if requires_registration(product) else "")
        ),
    }


def _current_offers(condition):
    now = timezone.now()
    return Offer.objects.filter(
        live_offers(),
        compatible_authenticity(),
        public_condition_filter(condition),
        variant__product__is_active=True,
        variant__is_current=True,
        variant__page__source__enabled=True,
        variant__page__source__store__is_active=True,
        seller__is_active=True,
        availability="in_stock",
        price_kind="cash",
        price_toman__gt=0,
        last_seen_at__gte=now - timedelta(hours=settings.PRICE_MAX_AGE_HOURS),
        last_seen_at__lte=now + timedelta(minutes=5),
    ).select_related("seller", "variant__page__source")


def eligible_offers(product, *, color="", condition="new", registration=None):
    filters = _filters(product, color, condition, registration)
    offers = _current_offers(filters["condition"]).filter(variant__product=product)
    offers = _exact_member_offers(offers, [product])
    if color:
        offers = filter_color(offers, color)
    if filters["registration"]:
        offers = offers.filter(public_registration_filter(filters["registration"]))
    return offers.order_by("price_toman", "pk")


def eligible_observed_quotes(product, quotes, *, color="", condition="new", registration=None):
    """Select comparable offers from an already validated observation cohort.

    Provisional, stale, unavailable and noncash quotes never enter a comparison.
    The caller must pass quotes from observed_price_quotes for this product.
    """
    filters = _filters(product, color, condition, registration)
    return [
        offer
        for offer in quotes
        if offer.match_confirmed
        and offer.observed_product_id == product.pk
        and offer.is_fresh
        and offer.availability == "in_stock"
        and offer.price_kind == "cash"
        and offer.price_toman > 0
        and offer.public_condition == filters["condition"]
        and (not filters["registration"] or offer.public_registration == filters["registration"])
        and (not normalize_text(color) or color_matches(offer.color, color))
    ]


def summarize_offer_rows(offers):
    """Use one materialized, sorted price cohort instead of repeated SQL aggregates."""
    offers = sorted(offers, key=lambda offer: (offer.price_toman, offer.pk))
    first = offers[0] if offers else None
    return {
        "min_price": first.price_toman if first else None,
        "max_price": offers[-1].price_toman if first else None,
        "store_count": len({(offer.seller_id, offer.display_seller) for offer in offers}),
        "site_count": len({offer.seller_id for offer in offers}),
        "offer_count": len(offers),
        "offer_id": first.pk if first else None,
        "offers": offers,
    }


def price_summaries(
    products,
    *,
    color="",
    condition="new",
    registration=None,
    min_price=None,
    max_price=None,
    member_ids=None,
):
    """Aggregate one catalog page/search corpus with the same eligibility policy."""
    products = list(products)
    if not products:
        return {}
    offers = _current_offers(normalize_text(condition) or "unknown").filter(
        variant__product_id__in=[p.pk for p in products]
    )
    offers = _exact_member_offers(offers, products, member_ids=member_ids)
    if min_price not in (None, ""):
        offers = offers.filter(price_toman__gte=min_price)
    if max_price not in (None, ""):
        offers = offers.filter(price_toman__lte=max_price)
    if color:
        offers = filter_color(offers, color)
    scoped = {p.pk: exact_registration(p) for p in products if exact_registration(p)}
    if registration == "any":
        pass
    elif normalize_text(registration):
        offers = offers.filter(public_registration_filter(normalize_text(registration)))
    else:
        required = [p.pk for p in products if requires_registration(p) and p.pk not in scoped]
        offers = offers.filter(~Q(variant__product_id__in=required) | Q(registration="registered"))
    # Select each qualifying offer once. A correlated minimum-offer subquery
    # repeats the full identity and freshness predicates for every product.
    rows = offers.order_by("variant__product_id", "price_toman", "pk").values_list(
        "variant__product_id", "price_toman", "pk", "seller_id", "merchant_name", "seller__name"
    )
    summaries = {}
    for product_id, group in groupby(rows.iterator(chunk_size=1000), key=itemgetter(0)):
        members = list(group)
        summaries[product_id] = {
            "min_price": members[0][1],
            "max_price": members[-1][1],
            "offer_id": members[0][2],
            "offer_count": len(members),
            "store_count": len({(row[3], row[4] or row[5]) for row in members}),
            "site_count": len({row[3] for row in members}),
        }
    return summaries


def price_summary(product, **kwargs):
    offers = eligible_offers(product, **kwargs)
    values = offers.aggregate(
        min_price=Min("price_toman"),
        max_price=Max("price_toman"),
        store_count=Count(merchant_key(), distinct=True),
        site_count=Count("seller_id", distinct=True),
        offer_count=Count("pk"),
    )
    return {
        **values,
        "offer_id": offers.values_list("pk", flat=True).first(),
        "offers": offers,
    }


def catalog_sellers(products):
    """Show all current sellers, including offers outside the price comparison."""
    sellers = {}
    products = list(products)
    for row in (
        _exact_member_offers(_current_offers("new"), products)
        .annotate(
            display_name=Case(
                When(merchant_name="", then=F("seller__name")), default=F("merchant_name")
            )
        )
        .filter(variant__product_id__in=[product.pk for product in products])
        .order_by("seller__name")
        .values("variant__product_id", "seller__name", "seller__slug", "display_name")
        .distinct()
    ):
        sellers.setdefault(row["variant__product_id"], []).append(
            {
                "name": row["display_name"],
                "platform": row["seller__name"],
                "slug": row["seller__slug"],
            }
        )
    return sellers


def catalog_price_summaries(products, **filters):
    """Keep comparable prices first; explicitly label other registration prices."""
    products = list(products)
    summaries = price_summaries(products, **filters)
    if not filters.get("registration"):
        missing = [
            p
            for p in products
            if p.pk not in summaries and requires_registration(p) and not exact_registration(p)
        ]
        for pk, summary in price_summaries(missing, **{**filters, "registration": "any"}).items():
            summaries[pk] = {**summary, "registration_unconfirmed": True}
    return summaries


def price_history(product, *, color="", condition="new", registration=None, known_visible=False):
    filters = _filters(product, color, condition, registration)
    scope = exact_registration(product)
    if scope and filters["registration"] != scope:
        return []
    # Resolve the authenticity predicate on this product's variants first.
    # Joining the two sides of its regex/JSON OR to the entire Offer table
    # produces an expensive plan on PostgreSQL, even for a single product.
    # Include historical revisions: the chart must not lose valid old prices.
    variants = SourceVariant.objects.filter(product_id=product.pk)
    if product.attributes.get("identity_contract") == "exact-v2":
        variants = variants.filter(
            pk__in=_exact_member_ids({product.pk: product}, current_only=False)
        )
    product_is_replica = BaseProduct.objects.filter(
        replica_entity(""), pk=product.pk
    ).exists()
    variant_claim = replica_entity("") | Q(page__title__iregex=REPLICA_PATTERN)
    variant_ids = list(
        variants.filter(variant_claim if product_is_replica else ~variant_claim)
        .order_by()
        .values_list("pk", flat=True)
    )
    if not variant_ids:
        return []
    offers = Offer.objects.filter(
        live_offers(apply_price_floor=not known_visible),
        public_offer_price_scope() if known_visible else Q(),
        variant_id__in=variant_ids,
        variant__product=product,
    )
    observations = PriceObservation.objects.filter(
        offer_id__in=list(offers.order_by().values_list("pk", flat=True)),
        price_toman__gt=0,
        availability="in_stock",
        observed_at__lte=timezone.now() + timedelta(minutes=5),
    ).order_by()
    days = {}
    for observed_at, price, conditions in observations.values_list(
        "observed_at", "price_toman", "conditions"
    ).iterator():
        if conditions.get("price_kind") != "cash":
            continue
        if color and not color_matches(conditions.get("color"), color):
            continue
        if (
            product.category.slug == "clothing"
            and product.attributes.get("identity_contract") == "exact-v2"
            and not color_matches(conditions.get("color"), product.attributes.get("colorway"))
        ):
            continue
        if any(
            wanted
            and (
                public_condition(conditions.get(field))
                if field == "condition"
                else normalize_text(conditions.get(field))
            )
            != wanted
            for field, wanted in filters.items()
            if field != "color"
        ):
            continue
        day = timezone.localtime(observed_at).date().isoformat()
        days[day] = min(days.get(day, price), price)
    return [{"day": day, "price": price} for day, price in sorted(days.items())]


def offer_price_history(offer):
    """Daily cash observations for this seller and the offer's current scope."""
    if offer.price_kind != "cash":
        return []
    observations = offer.observations.filter(
        price_toman__gt=0,
        availability="in_stock",
        conditions__price_kind="cash",
        conditions__registration=offer.registration,
        observed_at__lte=timezone.now() + timedelta(minutes=5),
    ).values_list("observed_at", "price_toman", "conditions")
    color = normalize_color(offer.color)
    days = {}
    for observed_at, price, conditions in observations.iterator():
        if normalize_color(conditions.get("color")) != color:
            continue
        if public_condition(conditions.get("condition")) != offer.public_condition:
            continue
        day = timezone.localtime(observed_at).date().isoformat()
        days[day] = min(days.get(day, price), price)
    return [{"day": day, "price": price} for day, price in sorted(days.items())]


def _cohort(offer):
    return (
        normalize_color(offer.color),
        offer.public_condition,
        offer.warranty,
        offer.registration,
        offer.shipping_toman,
    )


def price_anomalies(product, *, color="", condition="new", registration=None, offers=None):
    if offers is None:
        offers = list(
            eligible_offers(product, color=color, condition=condition, registration=registration)
        )
    result = []
    cohorts = {}
    for offer in offers:
        cohorts.setdefault(_cohort(offer), []).append(offer)
    for cohort in cohorts.values():
        prices_by_seller = {}
        for offer in cohort:
            prices_by_seller.setdefault(offer.seller_id, Decimal(offer.price_toman))
        if len(prices_by_seller) < 3:
            continue
        typical = median(prices_by_seller.values())
        for offer in cohort:
            if abs(Decimal(offer.price_toman) - typical) * 100 > typical * 35:
                result.append(
                    {
                        "offer_id": offer.pk,
                        "kind": "cross_store",
                        "price": offer.price_toman,
                        "message": "اختلاف قابل‌توجه با میانه پیشنهادهای هم‌شرایط؛ نیازمند بررسی",
                    }
                )
    # Fetch history once; only genuine in-stock observations enter temporal checks.
    recent = {}
    for observation in (
        PriceObservation.objects.filter(
            offer_id__in=[offer.pk for offer in offers],
            availability="in_stock",
            price_toman__gt=0,
            observed_at__lte=timezone.now() + timedelta(minutes=5),
        )
        .annotate(
            recency=Window(
                expression=RowNumber(),
                partition_by=[F("offer_id")],
                order_by=[F("observed_at").desc(), F("pk").desc()],
            )
        )
        .filter(recency__lte=2)
        .order_by("offer_id", "-observed_at", "-pk")
    ):
        records = recent.setdefault(observation.offer_id, [])
        if len(records) < 2:
            records.append(observation)
    for offer in offers:
        records = recent.get(offer.pk, [])
        if len(records) != 2:
            continue
        now, before = records
        current_conditions = {
            key: getattr(offer, key)
            for key in (
                "color",
                "condition",
                "warranty",
                "registration",
                "shipping_toman",
                "price_kind",
            )
        }
        if any(now.conditions.get(key) != value for key, value in current_conditions.items()):
            continue
        if (
            now.conditions == before.conditions
            and abs(now.price_toman - before.price_toman) * 100 > before.price_toman * 30
        ):
            result.append(
                {
                    "offer_id": offer.pk,
                    "kind": "change",
                    "price": now.price_toman,
                    "message": "تغییر بیش از ۳۰ درصد نسبت به مشاهده قبلی",
                }
            )
    return result
