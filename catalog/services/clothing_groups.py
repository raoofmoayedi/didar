"""Presentation groups for clothing, with each observed option kept independent."""

from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.urls import reverse
from django.utils import timezone

from catalog.models import Offer
from catalog.profiles import (
    EXACT_CONTRACT,
    EXACT_FIELDS,
    PROFILES,
    UNKNOWN,
    authenticity_attributes,
    missing_identity,
    normalize_attributes,
    normalize_brand,
    normalize_text,
)


def _known_label(value):
    if isinstance(value, (str, int, float)) and normalize_text(value) not in UNKNOWN:
        return str(value).strip()
    return ""


@dataclass
class ClothingOption:
    offer: Offer
    size: str
    color: str
    availability: str
    price: int | None
    is_stale: bool
    eligible: bool
    can_visit: bool


@dataclass
class ClothingGroup:
    representative: Offer
    title: str
    page_id: int
    seller_id: int
    options: list[ClothingOption]
    sizes: list[str]
    colors: list[str]
    available_sizes: list[str]
    available_colors: list[str]
    has_eligible_price: bool
    min_price: int | None
    max_price: int | None
    observed_price: int | None
    offer_count: int
    url: str
    is_clothing_group: bool = True


def _option(offer, now):
    oldest = now - timedelta(hours=settings.PRICE_MAX_AGE_HOURS)
    stale = not (oldest <= offer.last_seen_at <= now + timedelta(minutes=5))
    attributes = offer.variant.attributes
    price = offer.price_toman if offer.price_toman and offer.price_toman > 0 else None
    eligible = bool(
        not stale and offer.availability == "in_stock" and offer.price_kind == "cash" and price
    )
    offer.is_stale = stale
    offer.match_confirmed = bool(offer.variant.product_id)
    offer.comparison_eligible = False
    return ClothingOption(
        offer=offer,
        size=_known_label(attributes.get("size")) if isinstance(attributes, dict) else "",
        color=_known_label(offer.color),
        availability="unknown" if stale else offer.availability,
        price=price,
        is_stale=stale,
        eligible=eligible,
        can_visit=eligible,
    )


def _labels(options, field):
    """Deduplicate equivalent written labels without inventing size conversions."""
    result = {}
    for option in options:
        value = getattr(option, field)
        if value:
            result.setdefault(normalize_text(value), value)
    return list(result.values())


def _preference(option):
    return (
        not option.eligible,
        option.price is None,
        option.is_stale,
        option.availability != "in_stock",
        option.price or 0,
        option.offer.pk,
    )


def build_clothing_group(offers, *, now=None):
    """Build one seller/page card from its actual options, already filtered by the caller."""
    now = now or timezone.now()
    options = [_option(offer, now) for offer in offers]
    preferred = min(options, key=_preference)
    representative = preferred.offer
    page = representative.variant.page
    available = [option for option in options if option.eligible]
    prices = [option.price for option in available]
    detail_url = reverse("clothing_group", args=[page.pk, representative.seller_id])
    return ClothingGroup(
        representative=representative,
        title=page.title or representative.variant.title,
        page_id=page.pk,
        seller_id=representative.seller_id,
        options=options,
        sizes=_labels(options, "size"),
        colors=_labels(options, "color"),
        available_sizes=_labels(available, "size"),
        available_colors=_labels(available, "color"),
        has_eligible_price=bool(prices),
        min_price=min(prices) if prices else None,
        max_price=max(prices) if prices else None,
        observed_price=preferred.price,
        offer_count=len(options),
        url=f"{detail_url}?offer={representative.pk}",
    )


def group_source_offers(offers, *, sort="relevance", require_current_price=False):
    """Group only clothing offers from the same merchant listing; pass digital offers through."""
    groups = {}
    now = timezone.now()
    for offer in offers:
        if offer.variant.category.slug == "clothing":
            if require_current_price and not _option(offer, now).eligible:
                continue
            key = (offer.variant.page_id, offer.seller_id, offer.merchant_name)
        else:
            key = ("offer", offer.pk)
        groups.setdefault(key, []).append(offer)

    display = [
        build_clothing_group(rows, now=now) if key[0] != "offer" else rows[0]
        for key, rows in groups.items()
    ]

    def representative(item):
        return item.representative if isinstance(item, ClothingGroup) else item

    if sort in {"price_asc", "price_desc"}:
        display.sort(
            key=lambda item: representative(item).price_toman, reverse=sort == "price_desc"
        )
    elif sort == "newest":
        display.sort(
            key=lambda item: (
                max(option.offer.last_seen_at for option in item.options)
                if isinstance(item, ClothingGroup)
                else item.last_seen_at
            ),
            reverse=True,
        )
    return display


def _family_key(product):
    if product.category.slug != "clothing" or not product.family_id:
        return ("product", product.pk)
    family = product.family
    try:
        attrs = authenticity_attributes(
            normalize_attributes("clothing", product.attributes), product.title, product.model
        )
        if (
            family.category_id != product.category_id
            or normalize_brand(family.brand) != normalize_brand(product.brand)
            or normalize_text(family.model) != normalize_text(product.model)
            or missing_identity("clothing", product.brand, product.model, attrs)
        ):
            return ("product", product.pk)
    except (TypeError, ValueError):
        return ("product", product.pk)
    fields = (
        EXACT_FIELDS["clothing"]
        if attrs.get("identity_contract") == EXACT_CONTRACT
        else PROFILES["clothing"]["identity"]
    )
    return (
        "family",
        family.pk,
        *(str(attrs.get(field)) for field in fields if field != "size"),
    )


def group_verified_clothing(products, *, sort="relevance", require_current_price=False):
    """Collapse verified clothing size siblings for display only, after search filters."""
    groups = {}
    for product in products:
        if (
            require_current_price
            and product.category.slug == "clothing"
            and product.min_price is None
        ):
            continue
        groups.setdefault(_family_key(product), []).append(product)

    def preference(product):
        return (
            product.min_price is None,
            product.display_price is None,
            product.display_price or 0,
            product.pk,
        )

    display = []
    for members in groups.values():
        if len(members) < 2:
            display.extend(members)
            continue
        sizes = list(dict.fromkeys(normalize_text(p.attributes.get("size")) for p in members))
        if len(sizes) != len(members) or "" in sizes:
            display.extend(members)
            continue
        representative = min(members, key=preference)
        representative.is_clothing_family = True
        representative.clothing_family_title = representative.family.title
        representative.clothing_family_members = members
        representative.clothing_family_sizes = sizes
        display.append(representative)
    if sort == "price_asc":
        display.sort(key=lambda p: (p.display_price is None, p.display_price or 0))
    elif sort == "price_desc":
        display.sort(key=lambda p: (p.display_price is None, -(p.display_price or 0)))
    elif sort == "newest":
        display.sort(
            key=lambda p: max(m.created_at for m in getattr(p, "clothing_family_members", [p])),
            reverse=True,
        )
    return display
