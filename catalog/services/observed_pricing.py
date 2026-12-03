"""Read recorded merchant prices without changing verified comparison policy.

Quotes are observations, not an assertion of current stock or a confirmed match.
An unlinked current source item can be associated provisionally only with its
latest prior linked revision, and only without known identity contradictions.
No approval state is consulted and no product links or stored data are changed.
"""

from datetime import timedelta
from itertools import chain

from django.conf import settings
from django.core.paginator import Paginator
from django.db.models import Exists, OuterRef, Q, Subquery
from django.utils import timezone

from catalog.colors import color_matches, filter_color
from catalog.condition import public_condition_filter
from catalog.models import CatalogProduct, Category, MatchLabel, Offer, RetailerVariant
from catalog.profiles import (
    UNKNOWN,
    authenticity_attributes,
    identity_conflicts,
    normalize_attributes,
    normalize_brand,
    normalize_text,
)
from catalog.registration import public_registration_filter
from catalog.services.pricing import exact_registration, requires_registration
from catalog.services.visibility import (
    catalog_categories,
    compatible_authenticity,
    live_products,
    public_offer_origin_scope,
    public_offer_price_scope,
    scoped_compatible_variants,
    scoped_offer_origins,
)
from catalog.source_scope import source_scope_offer_matches


def public_observed_offers(
    *, now=None, include_unpriced=False, unlinked_only=False, linked_only=False
):
    """Return visible current observations, including unlinked items.

    Old, unavailable, noncash and unreviewed records remain inspectable. Future
    timestamps beyond the existing five-minute tolerance are not observations
    we can reliably present. Unlinked rows carry no claim about a CatalogProduct.
    Positive prices are required by default; include_unpriced also exposes
    unavailable or unpriced options for a public listing's variant selector.
    """
    now = now or timezone.now()
    product_visible = Q(variant__product__isnull=True)
    if not unlinked_only:
        linked = (
            Q(variant__product__is_active=True)
            & live_products("variant__product__")
            & compatible_authenticity()
        )
        product_visible = linked if linked_only else product_visible | linked
    offers = (
        _public_observed_candidates(now).filter(product_visible)
        .select_related(
            "seller",
            "variant__category",
            "variant__page__source__store",
        )
        .defer("variant__page__source__config")
    )
    if not unlinked_only:
        offers = offers.select_related("variant__product__category").defer(
            "variant__product__description"
        )
    return offers if include_unpriced else offers.filter(price_toman__gt=0)


def _public_observed_candidates(now):
    return Offer.objects.filter(
        public_offer_origin_scope(),
        catalog_categories("variant__category__"),
        public_offer_price_scope(),
        variant__is_current=True,
        last_seen_at__lte=now + timedelta(minutes=5),
    )


def public_observed_offer_subset(*, now=None, **filters):
    """Hydrate a small seller-page/offer cohort and validate its linked identities.

    Split the expensive cross-join authenticity predicate into the same scoped
    database checks used for canonical quotes. A larger or unsupported scope
    keeps the original queryset path; no result is invented or merged.
    """
    now = now or timezone.now()
    candidates = list(
        _public_observed_candidates(now)
        .filter(price_toman__gt=0, **filters)
        .select_related("seller", "variant__category", "variant__page__source__store",
                        "variant__product__category")
        .defer("variant__page__source__config", "variant__product__description")
        .order_by("pk")[:501]
    )
    if len(candidates) > 500:
        return list(public_observed_offers(now=now).filter(**filters).order_by("pk"))
    product_ids = {
        row.variant.product_id for row in candidates if row.variant.product_id is not None
    }
    if not product_ids:
        return candidates
    visible_ids = tuple(
        CatalogProduct.objects.filter(live_products(), pk__in=product_ids, is_active=True)
        .order_by().values_list("pk", flat=True)
    )
    members = scoped_compatible_variants(visible_ids, visible_categories=True, fresh=True)
    if members is None:
        return list(public_observed_offers(now=now).filter(**filters).order_by("pk"))
    allowed = set(members)
    return [
        row for row in candidates
        if row.variant.product_id is None or (row.variant_id, row.variant.product_id) in allowed
    ]


def _store_scope(store):
    return Q(seller_id=store.pk) | Q(variant__page__source__store_id=store.pk)


def store_observed_offer_ids(store, *, now=None):
    """Certify the ordered store IDs once, without joining replica regex to offers."""
    now = now or timezone.now()
    candidates = _public_observed_candidates(now).filter(_store_scope(store), price_toman__gt=0)
    rows = list(
        candidates.order_by("-last_seen_at", "pk")
        .values_list("pk", "variant_id", "variant__product_id")[:20001]
    )
    if len(rows) > 20000:
        return None
    if not any(product_id is not None for _, _, product_id in rows):
        return [pk for pk, _, _ in rows]
    product_ids = candidates.filter(variant__product_id__isnull=False).order_by().values(
        "variant__product_id"
    ).distinct()
    visible_ids = tuple(
        CatalogProduct.objects.filter(
            live_products(), is_active=True, pk__in=Subquery(product_ids)
        ).order_by().values_list("pk", flat=True)
    )
    # The background catalog refresh prepares this same membership independently
    # of visitor traffic. The page hydration below still checks current evidence.
    # With no prepared snapshot (including on a cold process), calculate it fresh.
    members = scoped_compatible_variants(visible_ids, visible_categories=True)
    if members is None:
        return None
    valid = set(members)
    return [
        pk for pk, variant_id, product_id in rows
        if product_id is None or (variant_id, product_id) in valid
    ]


def store_observed_offer_page(store, number, *, legacy_page=None, page_size=12, now=None):
    now = now or timezone.now()
    ids = store_observed_offer_ids(store, now=now)
    offers = (
        public_observed_offers(now=now)
        .filter(_store_scope(store))
        .defer(None)
        .select_related(None)
        .select_related("seller", "variant__category")
        .order_by("-last_seen_at", "pk")
    )
    paginator = Paginator(offers if ids is None else ids, page_size)
    if number is None and legacy_page is not None:
        legacy = Paginator(range(paginator.count), 24).get_page(legacy_page)
        number = max(0, legacy.start_index() - 1) // page_size + 1
    page = paginator.get_page(number)
    if ids is not None:
        # Hydrate only the visible rows. Recheck original visibility and
        # authenticity against current evidence in case ingestion changed them.
        selected = list(page.object_list)
        by_id = {offer.pk: offer for offer in offers.filter(pk__in=selected)}
        page.object_list = [by_id[pk] for pk in selected if pk in by_id]
    return page


def _scoped_linked_quotes(product_ids, now):
    """Separate exact variant membership from hydration of the small offer set."""
    origins = scoped_offer_origins()
    if origins is None:
        return None
    visible_ids = tuple(
        CatalogProduct.objects.filter(live_products(), pk__in=product_ids, is_active=True)
        .order_by()
        .values_list("pk", flat=True)
    )
    variants = scoped_compatible_variants(visible_ids, visible_categories=True)
    if variants is None:
        return None
    return (
        Offer.objects.filter(
            public_offer_price_scope(),
            variant_id__in=[pk for pk, _ in variants],
            variant__is_current=True,
            variant__product_id__in=visible_ids,
            seller_id__in=origins[0],
            last_seen_at__lte=now + timedelta(minutes=5),
            price_toman__gt=0,
        )
        .select_related(
            "seller",
            "variant__category",
            "variant__page__source__store",
            "variant__product__category",
        )
        .defer("variant__page__source__config", "variant__product__description")
    )


def public_observed_offer(pk):
    found = public_observed_offer_subset(pk=pk)
    if found:
        return found[0]
    previous = (
        Offer.objects.filter(
            catalog_categories("variant__category__"), pk=pk, variant__is_current=False
        )
        .values("seller_id", "variant_id", "variant__page_id", "variant__external_id")
        .first()
    )
    if not previous:
        return None
    found = public_observed_offer_subset(
        seller_id=previous["seller_id"],
        variant__page_id=previous["variant__page_id"],
        variant__external_id=previous["variant__external_id"],
    )
    if not found:
        return None
    current = found[0]
    target = previous["variant_id"]
    revision = current.variant
    while True:
        predecessor = revision.attributes.get("replayed_from_variant")
        if type(predecessor) is not int or not target <= predecessor < revision.pk:
            return None
        if predecessor == target:
            return current
        revision = RetailerVariant.objects.filter(
            pk=predecessor, page_id=revision.page_id, external_id=revision.external_id
        ).first()
        if not revision:
            return None


def _compatible_lineage(variant, product, category_slug):
    from catalog.comparison_identity import (
        NON_IPHONE_PHONE_COMPARISON_CONTRACT,
        comparison_conflicts,
        compatible_catalog_member,
        is_comparison_catalog,
    )

    if variant.category_id != product.category_id:
        return False
    if (
        category_slug == "laptop" and product.attributes.get("macbook_retail_unit") is True
    ) or product.attributes.get("comparison_contract") == NON_IPHONE_PHONE_COMPARISON_CONTRACT:
        return compatible_catalog_member(product, variant)
    try:
        left = normalize_attributes(category_slug, variant.attributes)
        right = normalize_attributes(category_slug, product.attributes)
        if left.get("identity_conflicts") or right.get("identity_conflicts"):
            return False
        left = authenticity_attributes(left, variant.title, variant.model, variant.page.title)
        right = authenticity_attributes(right, product.title, product.model)
        conflicts = comparison_conflicts if is_comparison_catalog(product) else identity_conflicts
        if conflicts(category_slug, left, right):
            return False
        for field, normalize in (("brand", normalize_brand), ("model", normalize_text)):
            current = normalize(getattr(variant, field))
            previous = normalize(getattr(product, field))
            if current not in UNKNOWN and previous not in UNKNOWN and current != previous:
                return False
    except (KeyError, TypeError, ValueError):
        return False
    return True


def replacement_source_offer(product):
    """Find one independently visible successor for a retired product membership.

    This is navigation to a source offer, not a quote for the canonical product.
    Incomplete identity must never become verified membership or a comparison
    price simply because a retailer refreshed the same SKU.
    """
    if product.variants.filter(is_current=True).exists():
        return None
    prior_pages = product.variants.filter(is_current=False).order_by().values("page_id")
    prior_assignment = RetailerVariant.objects.filter(
        page_id=OuterRef("variant__page_id"),
        external_id=OuterRef("variant__external_id"),
        revision__lt=OuterRef("variant__revision"),
        is_current=False,
        product__isnull=False,
    ).order_by("-revision", "-pk")
    candidates = (
        public_observed_offers(unlinked_only=True)
        .filter(variant__page_id__in=prior_pages, variant__category_id=product.category_id)
        .exclude(variant__status="rejected")
        .annotate(
            _prior_product_id=Subquery(prior_assignment.values("product_id")[:1]),
            _prior_variant_id=Subquery(prior_assignment.values("pk")[:1]),
        )
        .alias(
            _pair_rejected=Exists(
                MatchLabel.objects.filter(
                    variant_id=OuterRef("variant_id"),
                    product=product,
                    label="different",
                    is_active=True,
                )
            ),
        )
        .filter(_prior_product_id=product.pk, _pair_rejected=False)
        .order_by("pk")
    )
    found = None
    for offer in candidates:
        variant = offer.variant
        brand, model = normalize_brand(variant.brand), normalize_text(variant.model)
        if (
            brand in UNKNOWN
            or model in UNKNOWN
            or brand != normalize_brand(product.brand)
            or model != normalize_text(product.model)
            or not _compatible_lineage(variant, product, product.category.slug)
            or not Offer.objects.filter(
                variant_id=offer._prior_variant_id, seller_id=offer.seller_id
            ).exists()
        ):
            continue
        if found is not None:
            return None  # Do not pick an arbitrary store or SKU from several successors.
        found = offer
    return found


def observed_price_quotes(
    products,
    *,
    color="",
    condition="",
    registration=None,
    now=None,
    members=None,
    include_provisional=True,
    ranking_only=False,
):
    """Return ``{product_id: [Offer, ...]}`` with observation metadata.

    Filters are explicit: omitted condition/registration do not hide observed
    prices. Offers gain observed_product_id, match_confirmed, is_provisional,
    is_fresh, is_stale and comparison_eligible. Lists are ordered by amount/id;
    use observed_price_summary(...)["preferred_offer"] for an honest headline.
    """
    products = list(products)
    result = {product.pk: [] for product in products}
    visible = {
        product.pk: product
        for product in products
        if product.is_active and (settings.CATALOG_DEMO_ENABLED or not product.is_demo)
    }
    if not visible:
        return result
    now = now or timezone.now()
    oldest = now - timedelta(hours=settings.PRICE_MAX_AGE_HOURS)
    category_slugs = dict(
        Category.objects.filter(
            pk__in={product.category_id for product in visible.values()}
        ).values_list("pk", "slug")
    )
    from catalog.comparison_identity import catalog_identity, compatible_catalog_member
    from catalog.services.pricing import current_exact_members, member_evidence

    exact_products = {
        pk: product
        for pk, product in visible.items()
        if product.attributes.get("identity_contract") == "exact-v2"
    }
    exact_identities = {}
    confirmed_members = (
        current_exact_members(exact_products.values()) if members is None else members
    )
    confirmed_offers = _scoped_linked_quotes(visible, now)
    if confirmed_offers is None:
        confirmed_offers = public_observed_offers(now=now, linked_only=True).filter(
            variant__product_id__in=visible
        )

    if ranking_only:
        # Ranking needs seller, SKU evidence and prices, not a new copy of the
        # canonical product, merchant page, source and store for every offer.
        # The public view hydrates the displayed offers after pagination.
        confirmed_offers = confirmed_offers.defer(None).select_related(None).select_related(
            "seller", "variant__category"
        )

    def filtered(offers):
        if color:
            offers = filter_color(offers, color)
        for field, raw_value in (("condition", condition), ("registration", registration)):
            value = normalize_text(raw_value)
            if value and not (field == "registration" and value == "any"):
                offers = (
                    offers.filter(public_registration_filter(value))
                    if field == "registration"
                    else offers.filter(public_condition_filter(value))
                )
        return offers.order_by("price_toman", "pk")

    queries = [filtered(confirmed_offers)]
    if include_provisional:
        # An unlinked current SKU can only have a prior assignment on a page
        # with an earlier linked revision. Prefilter those pages before the
        # correlated latest-assignment lookup; never filter the lookup itself
        # by product, which would incorrectly fall back to an older assignment.
        prior_pages = (
            RetailerVariant.objects.filter(is_current=False, product_id__in=visible)
            .order_by()
            .values("page_id")
        )
        prior_assignment = RetailerVariant.objects.filter(
            page_id=OuterRef("variant__page_id"),
            external_id=OuterRef("variant__external_id"),
            revision__lt=OuterRef("variant__revision"),
            is_current=False,
            product__isnull=False,
        ).order_by("-revision", "-pk")
        provisional = (
            public_observed_offers(now=now, unlinked_only=True)
            .filter(variant__page_id__in=prior_pages)
            .annotate(
                _observed_previous_product_id=Subquery(prior_assignment.values("product_id")[:1])
            )
            .alias(
                _observed_pair_rejected=Exists(
                    MatchLabel.objects.filter(
                        variant_id=OuterRef("variant_id"),
                        product_id=OuterRef("_observed_previous_product_id"),
                        label="different",
                        is_active=True,
                    )
                )
            )
            .filter(
                _observed_previous_product_id__in=visible,
                _observed_pair_rejected=False,
            )
        )
        queries.append(filtered(provisional))
    for offer in chain.from_iterable(queries):
        variant = offer.variant
        confirmed = variant.product_id is not None
        product_id = variant.product_id if confirmed else offer._observed_previous_product_id
        product = visible[product_id]
        if ranking_only and confirmed:
            # Reuse the already loaded canonical product, without a lazy query.
            variant.product = product
        if not source_scope_offer_matches(product, offer):
            continue
        category_slug = category_slugs[product.category_id]
        scope = exact_registration(product)
        if scope and offer.registration != scope:
            continue
        if product_id in exact_products:
            if confirmed:
                # A crawler can change identity evidence between the two reads.
                # Require the same evidence that passed the cluster validation.
                if confirmed_members.get(variant.pk) != member_evidence(variant):
                    continue
            else:
                if product_id not in exact_identities:
                    exact_identities[product_id] = catalog_identity(product)
                if not compatible_catalog_member(
                    product, variant, canonical=exact_identities[product_id]
                ):
                    continue
            if category_slug == "clothing" and not color_matches(
                offer.color, product.attributes.get("colorway")
            ):
                continue
        if not confirmed and not _compatible_lineage(variant, product, category_slug):
            continue
        offer.observed_product_id = product_id
        offer.match_confirmed = confirmed
        offer.is_provisional = not confirmed
        offer.is_fresh = offer.last_seen_at >= oldest
        offer.is_stale = not offer.is_fresh
        offer.comparison_eligible = bool(
            confirmed
            and offer.is_fresh
            and offer.availability == "in_stock"
            and offer.price_kind == "cash"
            and offer.public_condition == "new"
            and (
                not requires_registration(product, category_slug=category_slug)
                or offer.registration == (scope or "registered")
            )
        )
        result[product_id].append(offer)
    if include_provisional:
        for rows in result.values():
            rows.sort(key=lambda offer: (offer.price_toman, offer.pk))
    return result


def observed_price_summary(offers):
    """Summarize observed amounts separately from verified comparable prices."""
    offers = sorted(offers, key=lambda offer: (offer.price_toman, offer.pk))

    def preference(offer):
        current_cash = (
            offer.is_fresh
            and offer.availability == "in_stock"
            and offer.price_kind == "cash"
            and offer.public_condition == "new"
        )
        return (0 if current_cash else 1 if offer.is_fresh else 2, offer.price_toman, offer.pk)

    minimum = offers[0] if offers else None
    preferred = min(offers, key=preference) if offers else None
    return {
        "min_price": minimum.price_toman if minimum else None,
        "max_price": offers[-1].price_toman if offers else None,
        "offer_count": len(offers),
        "store_count": len({(offer.seller_id, offer.display_seller) for offer in offers}),
        "site_count": len({offer.seller_id for offer in offers}),
        "offer_id": minimum.pk if minimum else None,
        "offers": offers,
        "min_offer": minimum,
        "preferred_offer": preferred,
    }


def catalog_summaries_from_quotes(
    products,
    quotes,
    *,
    color="",
    condition="new",
    registration=None,
    min_price=None,
    max_price=None,
):
    """Aggregate the validated, live offers already read for a catalog request."""
    result = {}
    condition = normalize_text(condition) or "unknown"
    color = normalize_text(color)
    for product in products:
        eligible = [
            offer
            for offer in quotes.get(product.pk, ())
            if offer.match_confirmed
            and offer.is_fresh
            and offer.availability == "in_stock"
            and offer.price_kind == "cash"
            and offer.public_condition == condition
            and (not color or color_matches(offer.color, color))
            and (min_price in (None, "") or offer.price_toman >= min_price)
            and (max_price in (None, "") or offer.price_toman <= max_price)
        ]
        if registration and registration != "any":
            eligible = [
                offer
                for offer in eligible
                if offer.public_registration == normalize_text(registration)
            ]
        unconfirmed = False
        if not registration and requires_registration(product) and not exact_registration(product):
            registered = [offer for offer in eligible if offer.registration == "registered"]
            if registered:
                eligible = registered
            elif eligible:
                unconfirmed = True
        if eligible:
            summary = observed_price_summary(eligible)
            result[product.pk] = {
                key: summary[key]
                for key in (
                    "min_price",
                    "max_price",
                    "store_count",
                    "site_count",
                    "offer_count",
                    "offer_id",
                )
            }
            if unconfirmed:
                result[product.pk]["registration_unconfirmed"] = True
    return result
