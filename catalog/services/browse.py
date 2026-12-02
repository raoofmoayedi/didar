"""Page-first browsing for unfiltered digital catalogs.

Relevance without a query is the existing priced-first, demo-last, title
ordering. Validate enough canonical prices to prove the requested page; do
not normalize every other product's identity just to render twelve cards.
"""

from datetime import timedelta

from django.conf import settings
from django.core.paginator import Page, Paginator
from django.db.models import Case, IntegerField, Value, When
from django.utils import timezone

from catalog.models import BaseProduct
from catalog.services.observed_pricing import (
    catalog_summaries_from_quotes,
    observed_price_quotes,
    public_observed_offers,
)
from catalog.services.price_display import attach_price_display
from catalog.services.visibility import public_catalog_products

PAGE_SIZE = 12
BROWSE_BATCH_SIZE = 24


def attach_browse_prices(products, *, now=None):
    """Exactly the same display-price policy used by ordinary search."""
    products = list(products)
    quotes = observed_price_quotes(products, now=now)
    summaries = catalog_summaries_from_quotes(products, quotes)
    empty = {"min_price": None, "store_count": 0}
    for product in products:
        attach_price_display(product, quotes[product.pk], summary=summaries.get(product.pk, empty))
        product.rank = 0
        product.matched_search_color = ""
    return products


def browse_product_page(category, page_number, *, now=None):
    products = BaseProduct.objects.filter(public_catalog_products(), is_active=True).select_related(
        "category", "family"
    )
    if category:
        products = products.filter(category__slug=category)
    # Only the ordering keys are needed for the complete catalog. Large
    # attributes/description objects and related models are loaded for the
    # page candidates, not for hundreds of invisible products.
    ordered = sorted(
        products.order_by().values_list("pk", "is_demo", "title"),
        key=lambda row: (row[1], row[2], row[0]),
    )
    # Count the complete catalog, but give the template only the actual page.
    paginator = Paginator(range(len(ordered)), PAGE_SIZE)
    window = paginator.get_page(page_number)
    start, end = (window.start_index() - 1, window.end_index()) if ordered else (0, 0)
    if not end:
        return Page([], window.number, paginator)
    priced, unpriced = [], []
    now = now or timezone.now()
    offset = 0
    batch_size = max(BROWSE_BATCH_SIZE, end * 2)
    while offset < len(ordered):
        ids = [row[0] for row in ordered[offset : offset + batch_size]]
        batch = {product.pk: product for product in products.filter(pk__in=ids)}
        for product in attach_browse_prices([batch[pk] for pk in ids if pk in batch], now=now):
            (priced if product.display_price is not None else unpriced).append(product)
        if len(priced) >= end:
            # Later rows have a greater title/demo priority within the priced
            # partition. They cannot change any card on this requested page.
            break
        # Sparse prices or deep pages must not cause one SQL round-trip per
        # tiny batch. Grow progressively while the requested page is unresolved.
        offset += batch_size
        batch_size *= 2
    return Page(
        (priced if settings.CATALOG_HIDE_UNPRICED else priced + unpriced)[start:end],
        window.number,
        paginator,
    )


def browse_source_pages(category, offer_page, group_page=None, *, now=None):
    """For digital products grouping is one offer per card; paginate in SQL."""
    now = now or timezone.now()
    stale_before = now - timedelta(hours=settings.PRICE_MAX_AGE_HOURS)
    offers = public_observed_offers(now=now, unlinked_only=True)
    if category:
        offers = offers.filter(variant__category__slug=category)
    offers = offers.alias(
        _browse_stale=Case(
            When(last_seen_at__lt=stale_before, then=Value(1)),
            default=Value(0),
            output_field=IntegerField(),
        ),
        _browse_unavailable=Case(
            When(availability="in_stock", then=Value(0)),
            default=Value(1),
            output_field=IntegerField(),
        ),
    ).order_by("_browse_stale", "_browse_unavailable", "price_toman", "pk")
    paginator = Paginator(offers, PAGE_SIZE)
    raw = paginator.get_page(offer_page)
    display = paginator.get_page(group_page or offer_page)

    def prepare(page):
        page.object_list = list(page.object_list)
        for offer in page.object_list:
            offer.search_rank = 0
            offer.is_stale = offer.last_seen_at < stale_before
            offer.match_confirmed = False
            offer.comparison_eligible = False
        return page

    raw = prepare(raw)
    return raw, raw if raw.number == display.number else prepare(display)
