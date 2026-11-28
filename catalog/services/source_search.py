"""Find merchant listings without promoting them to verified catalog products."""

import re
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from catalog.colors import filter_color, normalize_color
from catalog.profiles import UNKNOWN, normalize_attributes, normalize_text
from catalog.services.model_search import model_tokens
from catalog.services.observed_pricing import public_observed_offers
from catalog.services.search_aliases import (
    clothing_search_text,
    normalize_search_brand,
    normalize_search_text,
    supplementary_search_text,
)

_MODIFIERS = {"pro", "max", "plus", "mini", "ultra", "fe", "lite", "neo", "prime", "s", "t"}
_ACCESSORY = re.compile(
    r"\b(?:case|cover|charger|cable|protector|battery)\b|قاب|کاور|گلس|شارژر|باتری|کابل|محافظ"
)


def listing_matches(requested, variant):
    """A title hit is a search result, never evidence of cross-store identity."""
    brand = normalize_search_brand(variant.brand)
    if requested.brand and brand not in UNKNOWN and brand != requested.brand:
        return False
    if requested.network and "network" in variant.attributes.get("identity_conflicts", []):
        return False
    if (variant.category.slug == "phone" or requested.tokens[0] in {"iphone", "galaxy"}) and (
        _ACCESSORY.search(normalize_text(variant.title))
    ):
        return False
    if requested.matches(variant):
        return True
    # Prefer the supplied model; titles fill missing models, not contradictions.
    text = variant.model if normalize_text(variant.model) not in UNKNOWN else variant.title
    tokens = model_tokens(text)
    wanted = requested.tokens
    for start in range(len(tokens) - len(wanted) + 1):
        end = start + len(wanted)
        if tokens[start:end] != wanted:
            continue
        if end < len(tokens) and tokens[end] in _MODIFIERS:
            continue
        if (
            end < len(tokens)
            and re.fullmatch(r"[a-z]+", tokens[end])
            and tokens[end]
            not in {
                "gb",
                "tb",
                "ram",
                "storage",
                "capacity",
                "dual",
                "single",
                "sim",
                "ch",
                "za",
                "hn",
                "ll",
                "a",
                "new",
                "used",
                "refurbished",
            }
        ):
            continue
        if (
            end < len(tokens)
            and tokens[end].isdigit()
            and tokens[end]
            not in {
                "32",
                "64",
                "128",
                "256",
                "512",
                "1024",
                "2048",
            }
        ):
            continue
        if requested.network:
            network_text = normalize_text(f"{text} {variant.attributes.get('network', '')}")
            if not re.search(r"(?<!\w)" + requested.network[0] + r"\s*g(?!\w)", network_text):
                continue
        return True
    return False


def search_source_offers(
    requested=None,
    *,
    terms="",
    category="",
    brand="",
    attributes=None,
    min_price=None,
    max_price=None,
    sort="relevance",
    **filters,
):
    offers = public_observed_offers(unlinked_only=True).defer("variant__page__source__config")
    if category:
        offers = offers.filter(variant__category__slug=category)
    if min_price not in (None, ""):
        offers = offers.filter(price_toman__gte=min_price)
    if max_price not in (None, ""):
        offers = offers.filter(price_toman__lte=max_price)
    color = filters.get("color")
    if color:
        offers = filter_color(offers, color)
        if any(value not in (None, "") for value in (min_price, max_price)):
            offers = offers.filter(
                availability="in_stock",
                price_kind="cash",
                last_seen_at__gte=timezone.now() - timedelta(hours=settings.PRICE_MAX_AGE_HOURS),
            )
    for key in ("condition", "registration"):
        if filters.get(key) and filters[key] != "any":
            offers = offers.filter(**{key: normalize_text(filters[key])})
    result = []
    stale_before = timezone.now() - timedelta(hours=settings.PRICE_MAX_AGE_HOURS)
    for offer in offers.order_by("pk"):
        variant = offer.variant
        if brand and normalize_search_brand(variant.brand) != normalize_search_brand(brand):
            continue
        if requested is not None and not listing_matches(requested, variant):
            continue
        if requested is None and terms:
            haystack = normalize_search_text(
                f"{variant.title} {variant.brand} {variant.model} {variant.category.name}"
                + (
                    " " + clothing_search_text(variant.attributes, color=offer.color)
                    if variant.category.slug == "clothing"
                    else (
                        f" {offer.color} {normalize_color(offer.color)} "
                        + supplementary_search_text(variant.category.slug, variant.attributes)
                    )
                )
            )
            if variant.category.slug == "clothing":
                if not all(
                    re.search(r"(?<!\w)" + re.escape(token) + r"(?!\w)", haystack)
                    for token in terms.split()
                ):
                    continue
            elif not all(token in haystack for token in terms.split()):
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
        offer.is_stale = offer.last_seen_at < stale_before
        offer.match_confirmed = False
        offer.comparison_eligible = False
        result.append(offer)
    if sort in {"price_asc", "price_desc"}:
        result.sort(key=lambda o: o.price_toman, reverse=sort == "price_desc")
    elif sort == "newest":
        result.sort(key=lambda o: o.last_seen_at, reverse=True)
    else:
        result.sort(key=lambda o: (o.is_stale, o.availability != "in_stock", o.price_toman, o.pk))
    return result
