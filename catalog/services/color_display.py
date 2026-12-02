"""Keep a displayed photograph and price attached to their recorded color."""

from collections import defaultdict
from urllib.parse import urlencode

from django.urls import reverse

from catalog.models import Offer


def qualify_offer_images(offers):
    """Withdraw image-specific confidence when current colors share one photo."""
    from catalog.colors import normalize_color

    offers = list(offers)
    if all(hasattr(offer, "color_image_confirmed") for offer in offers):
        return offers
    pages = {offer.variant.page_id for offer in offers if offer.variant.image_color_confirmed}
    colors = defaultdict(set)
    if pages:
        for page, url, color in (
            Offer.objects.filter(variant__is_current=True, variant__page_id__in=pages)
            .exclude(variant__image_url="")
            .values_list("variant__page_id", "variant__image_url", "color")
        ):
            key = normalize_color(color)
            if key:
                colors[(page, url)].add(key)
    for offer in offers:
        variant = offer.variant
        offer.color_image_confirmed = bool(
            variant.image_color_confirmed
            and variant.image_url
            and normalize_color(offer.color)
            and len(colors.get((variant.page_id, variant.image_url), ())) <= 1
        )
    return offers


def image_color_confirmed(offer):
    """Read presentation confidence, including the shared-photo safeguard."""
    if not hasattr(offer, "color_image_confirmed"):
        qualify_offer_images([offer])
    return offer.color_image_confirmed


def attach_product_color_display(product, quotes, *, requested_color="", priced_offer=None):
    from catalog.colors import normalize_color

    requested = normalize_color(requested_color)
    price_color = normalize_color(priced_offer.color) if priced_offer else ""
    product.selected_color = requested
    product.display_price_color = price_color
    target = requested or price_color
    product.display_image_confirmed = False
    product.color_image_caption = ""
    candidates = list(quotes)
    if priced_offer and all(offer.pk != priced_offer.pk for offer in candidates):
        candidates.append(priced_offer)
    qualify_offer_images(candidates)
    if target:
        candidates = [
            offer
            for offer in candidates
            if normalize_color(offer.color) == target and offer.variant.image_url
        ]
        candidates.sort(
            key=lambda offer: (
                not offer.color_image_confirmed,
                priced_offer is None or offer.pk != priced_offer.pk,
                offer.pk,
            )
        )
        if candidates:
            selected = candidates[0]
            product.display_image_url = selected.variant.image_url
            product.display_image_confirmed = selected.color_image_confirmed
            product.color_image_caption = (
                f"عکس رنگ {target}"
                if selected.color_image_confirmed
                else "تصویر عمومی محصول؛ رنگ عکس تأیید نشده است"
            )
        elif requested:
            product.display_image_url = ""
            product.color_image_caption = "تصویر این رنگ در دسترس نیست"
        else:
            product.display_image_url = product.image_url
            if product.image_url:
                product.color_image_caption = "تصویر عمومی محصول؛ رنگ عکس تأیید نشده است"
    else:
        product.display_image_url = (
            priced_offer.variant.image_url
            if priced_offer and priced_offer.variant.image_url
            else product.image_url
        )
    return product


def product_color_options(product, colors, filters, explicit_filters, *, offers=None):
    """Visible color choices have prices calculated from the same offer cohort."""
    from catalog.colors import normalize_color
    from catalog.services.pricing import eligible_offers

    selected = normalize_color(filters.get("color"))
    keys = {normalize_color(color) for color in colors} - {""}
    if selected:
        keys.add(selected)
    if not keys:
        return []
    conditions = {key: filters[key] for key in ("condition", "registration") if filters.get(key)}
    prices = {}
    all_prices = []
    for offer in eligible_offers(product, **conditions) if offers is None else offers:
        all_prices.append(offer.price_toman)
        key = normalize_color(offer.color)
        if key:
            prices[key] = min(prices.get(key, offer.price_toman), offer.price_toman)
    query = {key: value for key, value in conditions.items() if key in explicit_filters}
    url = reverse("product", args=[product.pk])
    options = []
    for key in ["", *sorted(keys)]:
        params = {**query, **({"color": key} if key else {})}
        price = prices.get(key) if key else min(all_prices, default=None)
        options.append(
            {
                "label": key or "همه رنگ‌ها",
                "url": url + ("?" + urlencode(params) if params else ""),
                "color": key,
                "price": price,
                "selected": key == selected,
                "stock_label": "" if price is not None else "قیمت قابل مقایسه در دسترس نیست",
            }
        )
    return options
