"""Find merchant listings without promoting them to verified catalog products."""

import re
from datetime import timedelta
from types import SimpleNamespace

from django.conf import settings
from django.utils import timezone

from catalog.colors import color_matches, filter_color, normalize_color
from catalog.condition import public_condition_filter
from catalog.profiles import UNKNOWN, normalize_attributes, normalize_text
from catalog.services.model_search import model_fragment_matches, model_tokens, smartphone_relevance
from catalog.services.numeric_ranges import matches_numeric_ranges
from catalog.services.observed_pricing import public_observed_offers
from catalog.services.search_aliases import (
    clothing_search_text,
    normalize_search_brand,
    normalize_search_text,
    supplementary_search_text,
)
from catalog.services.search_preferences import preference_score
from catalog.services.visual_search import visual_rank

_ACCESSORY = re.compile(
    r"\b(?:case|cover|charger|cable|protector|battery)\b|قاب|کاور|گلس|شارژر|باتری|کابل|محافظ"
)


def listing_matches(requested, variant):
    """A title hit is a search result, never evidence of cross-store identity."""
    brand = normalize_search_brand(variant.brand)
    if requested.brand and brand not in UNKNOWN and brand != requested.brand:
        return False
    conflicts = variant.attributes.get("identity_conflicts", [])
    if "model" in conflicts or (requested.network and "network" in conflicts):
        return False
    if (variant.category.slug == "phone" or requested.tokens[0] in {"iphone", "galaxy"}) and (
        _ACCESSORY.search(normalize_text(variant.title))
    ):
        return False
    model_match = requested.matches(variant)
    if model_match or requested.macbook:
        return model_match
    # Prefer the supplied model; titles fill missing models, not contradictions.
    text = variant.model if normalize_text(variant.model) not in UNKNOWN else variant.title
    tokens = model_tokens(text, strip_region=not requested.region_requested)
    if requested.network:
        network_text = normalize_text(f"{text} {variant.attributes.get('network', '')}")
        if not re.search(r"(?<!\w)" + requested.network[0] + r"\s*g(?!\w)", network_text):
            return False
    return model_fragment_matches(requested.tokens, tokens)


def observed_model_names(requested, *, category="", brand=""):
    """Bound catalog expansion to visible, observed model names with query anchors."""
    offers = public_observed_offers(unlinked_only=True)
    if category:
        offers = offers.filter(variant__category__slug=category)
    if brand:
        offers = offers.filter(variant__brand__iexact=normalize_search_brand(brand))
    number = max((token for token in requested.tokens if token.isdigit()), key=len)
    word = max(
        (token for token in requested.tokens if token.isascii() and token.isalpha()),
        key=len,
        default="",
    )
    offers = offers.filter(variant__model__icontains=number)
    if len(word) > 1:
        offers = offers.filter(variant__model__icontains=word)
    return list(
        offers.order_by("variant__brand", "variant__model")
        .values_list("variant__brand", "variant__model")
        .distinct()[:500]
    )


def search_source_offers(
    requested=None,
    *,
    terms="",
    category="",
    brand="",
    attributes=None,
    numeric_ranges=None,
    min_price=None,
    max_price=None,
    sort="relevance",
    in_stock=False,
    smartphone=False,
    preferred_color="",
    product_terms="",
    criteria=(),
    preference_family=None,
    visual=None,
    **filters,
):
    offers = public_observed_offers(unlinked_only=True)
    # Every candidate needs its variant and seller, but digital search never
    # reads the merchant page/source while ranking. Keep those joins for the
    # visibility predicates, without constructing three extra model instances
    # per rejected offer. The API fetches the page chain only for its result page.
    if not settings.CATALOG_CLOTHING_ENABLED or (category and category != "clothing"):
        offers = offers.select_related(None).select_related("variant__category", "seller")
    if category:
        offers = offers.filter(variant__category__slug=category)
    if min_price not in (None, ""):
        offers = offers.filter(price_toman__gte=min_price)
    if max_price not in (None, ""):
        offers = offers.filter(price_toman__lte=max_price)
    color = filters.get("color")
    if color:
        offers = filter_color(offers, color)
    budgeted = any(value not in (None, "") for value in (min_price, max_price))
    stale_before = timezone.now() - timedelta(hours=settings.PRICE_MAX_AGE_HOURS)
    if budgeted or in_stock:
        offers = offers.filter(availability="in_stock", last_seen_at__gte=stale_before)
    if budgeted:
        offers = offers.filter(price_kind="cash")
    for key in ("condition", "registration"):
        if filters.get(key) and filters[key] != "any":
            value = normalize_text(filters[key])
            offers = (
                offers.filter(public_condition_filter(value))
                if key == "condition"
                else offers.filter(**{key: value})
            )
    if requested is not None:
        # Exact/partial model matching only needs identity fields. Read a
        # narrow projection first, then construct full Offer objects for
        # matching variants rather than every listing in the category.
        matched = set()
        for pk, title, name, model, attributes_data, slug in (
            offers.order_by()
            .values_list(
                "variant_id",
                "variant__title",
                "variant__brand",
                "variant__model",
                "variant__attributes",
                "variant__category__slug",
            )
            .distinct()
        ):
            variant = SimpleNamespace(
                title=title,
                brand=name,
                model=model,
                attributes=attributes_data,
                category=SimpleNamespace(slug=slug),
            )
            if listing_matches(requested, variant):
                matched.add(pk)
        offers = offers.filter(variant_id__in=matched)
    candidates = []
    tokens = terms.split()
    for offer in offers.order_by("pk"):
        variant = offer.variant
        form_factor = smartphone_relevance(variant) if smartphone else 0
        if form_factor is None:
            continue
        if brand and normalize_search_brand(variant.brand) != normalize_search_brand(brand):
            continue
        if requested is not None and not listing_matches(requested, variant):
            continue
        if attributes:
            try:
                wanted = normalize_attributes(variant.category.slug, attributes)
                actual = normalize_attributes(variant.category.slug, variant.attributes)
            except ValueError:
                continue
            if wanted.keys() != attributes.keys() or any(
                actual.get(k) != v for k, v in wanted.items()
            ):
                continue
        if not matches_numeric_ranges(variant.category.slug, variant.attributes, numeric_ranges):
            continue
        known_color = normalize_color(offer.color) if tokens or preferred_color else ""
        color_hit = bool(preferred_color) and color_matches(known_color, preferred_color)
        if preferred_color and known_color and not color_hit:
            continue
        lexical = 0.0
        text_hit = True
        preference = preference_score(variant, criteria)
        if requested is None and tokens:
            haystack = normalize_search_text(
                f"{variant.title} {variant.brand} {variant.model} {variant.category.name}"
                + (
                    " " + clothing_search_text(variant.attributes, color=offer.color)
                    if variant.category.slug == "clothing"
                    else (
                        f" {offer.color} {known_color} "
                        + supplementary_search_text(variant.category.slug, variant.attributes)
                    )
                )
            )
            if preference_family and not preference_family.search(haystack):
                continue
            hits = sum(
                bool(re.search(r"(?<!\w)" + re.escape(token) + r"(?!\w)", haystack))
                if variant.category.slug == "clothing"
                else token in haystack
                for token in tokens
            )
            lexical = hits / len(tokens)
            phrase_hit = bool(product_terms) and bool(
                re.search(r"(?<!\w)" + re.escape(product_terms) + r"(?!\w)", haystack)
            )
            priority_match = criteria and preference >= 2 ** (len(criteria) - 1)
            text_hit = hits == len(tokens) or phrase_hit or priority_match
            lexical += 0.15 if phrase_hit else 0
        if not text_hit and visual is None:
            continue
        candidates.append((offer, lexical, text_hit, color_hit, form_factor, preference))

    scores = visual.scores(offer.variant.image_url for offer, *_ in candidates) if visual else {}
    result = []
    for offer, lexical, text_hit, color_hit, form_factor, preference in candidates:
        similarity = scores.get(offer.variant.image_url, 0)
        if not similarity and (not text_hit or (preferred_color and not color_hit)):
            continue
        if preferred_color and not offer.variant.image_color_confirmed:
            similarity *= 0.85
        offer.search_rank = visual_rank(lexical, similarity) + (0.35 if color_hit else 0)
        offer.search_rank += 0.25 * form_factor
        offer.search_rank += preference
        offer.is_stale = offer.last_seen_at < stale_before
        offer.match_confirmed = False
        offer.comparison_eligible = False
        result.append(offer)
    if sort in {"price_asc", "price_desc"}:
        result.sort(key=lambda o: o.price_toman, reverse=sort == "price_desc")
    elif sort == "newest":
        result.sort(key=lambda o: o.last_seen_at, reverse=True)
    else:
        result.sort(
            key=lambda o: (
                -o.search_rank,
                o.is_stale,
                o.availability != "in_stock",
                o.price_toman,
                o.pk,
            )
        )
    return result
