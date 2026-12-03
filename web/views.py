import hashlib
from collections import Counter
from datetime import timedelta
from functools import wraps
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Page, Paginator
from django.db import connection, transaction
from django.db.models import Avg, Count, Exists, Max, OuterRef, Q, prefetch_related_objects
from django.http import FileResponse, Http404, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST, require_safe

from catalog.colors import color_matches, normalize_color
from catalog.models import (
    BaseProduct,
    Category,
    CrawlRun,
    InteractionEvent,
    MatchDecision,
    MerchantDiscoveryRun,
    ModelRun,
    Offer,
    ProductRating,
    Report,
    ReviewTask,
    Source,
    SourceVariant,
    Store,
)
from catalog.profiles import CLOTHING_ATTRIBUTES, LABELS, PROFILES, UNKNOWN, normalize_text
from catalog.services.browse import (
    PAGE_SIZE,
    attach_browse_prices,
    browse_catalog_page,
    browse_product_page,
    browse_source_pages,
    combined_page_number,
)
from catalog.services.clothing_groups import (
    ClothingGroup,
    build_clothing_group,
    group_source_offers,
    group_verified_clothing,
)
from catalog.services.color_display import (
    attach_product_color_display,
    image_color_confirmed,
    product_color_options,
    qualify_offer_images,
)
from catalog.services.compare_intent import interpret_comparison
from catalog.services.model_search import SearchResults
from catalog.services.observed_pricing import (
    catalog_summaries_from_quotes,
    observed_price_quotes,
    observed_price_summary,
    public_observed_offer,
    public_observed_offers,
    replacement_source_offer,
)
from catalog.services.price_display import attach_price_display
from catalog.services.pricing import (
    catalog_price_summaries,
    eligible_observed_quotes,
    exact_registration,
    offer_price_history,
    price_anomalies,
    price_history,
    requires_registration,
    summarize_offer_rows,
)
from catalog.services.search import record_interaction, search_products
from catalog.services.search_aliases import normalize_search_brand
from catalog.services.search_registry import BOOLEAN_FIELDS, search_registry
from catalog.services.variant_navigation import family_variants, source_variant_options
from catalog.services.visibility import (
    catalog_categories,
    compatible_authenticity,
    live_data,
    live_offers,
    live_products,
    public_catalog_products,
    public_offer_price_scope,
    scoped_compatible_variants,
)
from ingestion.monitoring import crawl_health
from ingestion.product_images import CONTENT_TYPES, cached_original_for_key, image_file
from ingestion.product_thumbnails import thumbnail_file
from web.browse_cache import cached_home_catalog, public_browse_cache
from web.forms import QUERY_FILTER_FIELDS, OfferFilterForm, ReportForm, ReviewQueueForm, SearchForm
from web.url_safety import display_image_url, safe_http_url, source_product_url


def staff_required(view):
    @never_cache
    @login_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_staff:
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapped


INTERNAL_SPEC_FIELDS = {
    "part_number",
    "gtin",
    "article_number",
    "style_code",
    "package_signature",
    "revision",
}
INTERNAL_SPEC_LABELS = {normalize_text(LABELS[key]) for key in INTERNAL_SPEC_FIELDS} | {
    "mpn",
    "sku",
    "ean",
    "upc",
    "gtin",
    "part number",
    "manufacturer part number",
    "پارت نامبر",
    "شماره قطعه",
    "شناسه کالا",
    "کد کالا",
    "شناسه محصول",
    "بارکد",
    "کد محصول",
}


def useful_spec(label, value):
    return (
        normalize_text(label) not in INTERNAL_SPEC_LABELS
        and value is not None
        and (not isinstance(value, str) or normalize_text(value) not in UNKNOWN | {"-", "—"})
    )


def product_rows(product):
    labels = PROFILES.get(product.category.slug, {}).get("labels", {})
    return [
        (labels[key], value)
        for key, value in product.attributes.items()
        if key in labels and key not in INTERNAL_SPEC_FIELDS and useful_spec(labels[key], value)
    ]


def decorate(products):
    products = list(products)
    for product in products:
        product.hide_unpriced = settings.CATALOG_HIDE_UNPRICED
    quotes = observed_price_quotes([p for p in products if not hasattr(p, "observed_quotes")])
    summary_products = [p for p in products if not hasattr(p, "min_price")]
    summaries = catalog_summaries_from_quotes(
        [p for p in summary_products if p.pk in quotes], quotes
    )
    summaries.update(catalog_price_summaries([p for p in summary_products if p.pk not in quotes]))
    qualify_offer_images(
        offer
        for product in products
        for offer in getattr(product, "observed_quotes", quotes.get(product.pk, []))
    )
    availability = {}
    now = timezone.now()
    oldest_observation = now - timedelta(hours=settings.PRICE_MAX_AGE_HOURS)
    latest_observation = now + timedelta(minutes=5)
    current_offers = Offer.objects.filter(
        live_offers(),
        compatible_authenticity(),
        variant__product_id__in=[p.pk for p in products],
        variant__is_current=True,
        variant__page__source__enabled=True,
        variant__page__source__store__is_active=True,
        seller__is_active=True,
    )
    # Any confirmed observation with fresh non-unavailable stock (or an old
    # observation, which is unknown stock) already disproves an all-stores
    # unavailable claim. Only the remaining products need a second DB read,
    # including unpriced offers that are not part of observed_quotes.
    needs_stock_check = [
        product.pk
        for product in products
        if not any(
            offer.match_confirmed
            and not (
                oldest_observation <= offer.last_seen_at <= latest_observation
                and offer.availability in {"out_of_stock", "discontinued"}
            )
            for offer in getattr(product, "observed_quotes", quotes.get(product.pk, []))
        )
    ]
    # Only the stock flag and observation time are needed for this secondary
    # read. Do not load all the variants, pages and source configurations again.
    for product_id, stock, last_seen_at in (
        current_offers.filter(variant__product_id__in=needs_stock_check)
        .order_by()
        .values_list("variant__product_id", "availability", "last_seen_at")
    ):
        # Old or future-dated observations cannot establish current stock.
        # Keep them unknown so one fresh unavailable seller cannot turn the
        # unverified state of another seller into an all-shops stock claim.
        stock = stock if oldest_observation <= last_seen_at <= latest_observation else "unknown"
        availability.setdefault(product_id, set()).add(stock)
    for product in products:
        summary = None
        if not hasattr(product, "min_price"):
            summary = summaries.get(product.pk, {"min_price": None, "store_count": 0})
        attach_price_display(
            product,
            getattr(product, "observed_quotes", quotes.get(product.pk, [])),
            summary=summary,
        )
    # Normally the displayed offer is already present in observed_quotes.
    # Fetch full related records only for the uncommon legacy fallback.
    fallback_ids = {
        product.price_offer_id
        for product in products
        if not product.display_offer and getattr(product, "price_offer_id", None)
    }
    offers_by_id = {
        offer.pk: offer
        for offer in current_offers.filter(pk__in=fallback_ids)
        .select_related("seller", "variant__page__source")
        .defer("variant__page__source__config")
    }
    # Search's ranking scan does not hydrate merchant pages for rejected
    # products. Fetch the small displayed cohort in bulk before card rendering.
    prefetch_related_objects(
        [
            offer
            for product in products
            if (offer := product.display_offer
                or offers_by_id.get(getattr(product, "price_offer_id", None)))
        ],
        "variant__page__source__store",
    )
    for product in products:
        offer = product.display_offer or offers_by_id.get(getattr(product, "price_offer_id", None))
        attach_product_color_display(
            product,
            product.observed_quotes,
            requested_color=getattr(product, "selected_color", ""),
            priced_offer=offer,
        )
        product.price_source = offer_source(offer) if offer else None
        product.empty_price_label = "قیمت قابل نمایش موجود نیست"
        if availability.get(product.pk) and availability[product.pk] <= {
            "out_of_stock",
            "discontinued",
        }:
            product.empty_price_label = "ناموجود در فروشگاه‌های بررسی‌شده"
    return products


def offer_source(offer):
    if offer.seller.is_demo:
        return None
    url = source_product_url(offer.variant.page)
    if not url:
        return None
    return {
        "url": url,
        "name": offer.seller.name,
        "seller": offer.display_seller,
        "checked_at": offer.last_seen_at,
        "color": offer.color,
    }


@require_safe
def product_image(request, key, extension):
    try:
        stream = image_file(key, extension).open("rb")
    except FileNotFoundError as error:
        raise Http404("تصویر در دسترس نیست.") from error
    response = FileResponse(stream, content_type=CONTENT_TYPES[extension])
    response["Cache-Control"] = "public, max-age=3600"
    return response


@require_safe
def product_thumbnail(request, key, version):
    try:
        stream = thumbnail_file(key, version).open("rb")
    except FileNotFoundError:
        original = cached_original_for_key(key)
        if original is None:
            raise Http404("Image unavailable") from None
        # A client might have cached HTML while a derivative was moved/removed.
        return redirect("product_image", key=key, extension=original.suffix[1:])
    response = FileResponse(stream, content_type="image/webp")
    response["Cache-Control"] = "public, max-age=31536000, immutable"
    return response


def _build_home_catalog_context():
    categories = list(Category.objects.filter(catalog_categories()).order_by("order", "pk"))
    active_products = BaseProduct.objects.filter(public_catalog_products(), is_active=True)
    # The shortlist already reads the lightweight membership of all products.
    # Count categories from that same read instead of planning a separate
    # aggregate over catalog visibility. Price-bearing public candidates
    # need no second correlated recorded-price existence check.
    if settings.CATALOG_HIDE_UNPRICED:
        candidates = [
            (*row, True)
            for row in active_products.order_by().values_list("pk", "category_id", "is_demo")
        ]
    else:
        recorded_price = Offer.objects.filter(
            variant__product_id=OuterRef("pk"),
            variant__is_current=True,
            variant__page__source__enabled=True,
            variant__page__source__store__is_active=True,
            seller__is_active=True,
            price_toman__gt=0,
            last_seen_at__lte=timezone.now() + timedelta(minutes=5),
        )
        candidates = list(
            active_products.annotate(has_recorded_price=Exists(recorded_price))
            .order_by()
            .values_list("pk", "category_id", "is_demo", "has_recorded_price")
        )
    canonical_counts = Counter(row[1] for row in candidates)
    # Digital browsing shows one card per active BaseProduct and one per
    # independently visible, unlinked source offer. Counting only base products
    # would advertise an empty category even when it contains thousands of cards.
    unlinked_categories = {
        category_id: (total, representative)
        for category_id, total, representative in (
            public_observed_offers(unlinked_only=True)
            .exclude(variant__category__slug="clothing")
            .order_by()
            .values("variant__category_id")
            .annotate(total=Count("pk"), representative=Max("pk"))
            .values_list("variant__category_id", "total", "representative")
        )
    }
    for category in categories:
        category.product_count = canonical_counts.get(category.pk, 0)
        category.display_count = category.product_count + unlinked_categories.get(
            category.pk, (0, None)
        )[0]
    popularity = dict(
        InteractionEvent.objects.filter(day__gte=timezone.localdate() - timedelta(days=30))
        .values_list("product_id")
        .annotate(count=Count("id"))
    )
    # The homepage needs one card per category. Prioritize products with a
    # recorded current offer and verify prices only for a small shortlist.
    candidates.sort(
        key=lambda row: (row[2], not row[3], -popularity.get(row[0], 0), row[0]),
    )
    shortlist = {}
    for pk, category_id, _, _ in candidates:
        ids = shortlist.setdefault(category_id, [])
        if len(ids) < 4:
            ids.append(pk)
    candidates = list(
        active_products.filter(pk__in=[pk for ids in shortlist.values() for pk in ids])
        .select_related("category", "family")
        .order_by("pk")
    )
    ranked = {}
    for product in sorted(candidates, key=lambda p: (p.is_demo, -popularity.get(p.pk, 0), p.pk)):
        group = ranked.setdefault(product.category_id, [])
        # Real products take priority over demo products even without a price.
        if not group or group[0].is_demo == product.is_demo:
            group.append(product)
    now = timezone.now()
    attach_browse_prices([group[0] for group in ranked.values()], now=now)
    # A priced top-priority card is already the winner. Only check the other
    # brief-listed candidates for categories whose top card has no price.
    fallbacks = [
        candidate
        for group in ranked.values()
        if group[0].display_price is None
        for candidate in group[1:]
    ]
    attach_browse_prices(fallbacks, now=now)
    featured = {
        category_id: group[0]
        if group[0].display_price is not None
        else next((p for p in group[1:] if p.display_price is not None), group[0])
        for category_id, group in ranked.items()
    }
    products = [featured[category.pk] for category in categories if category.pk in featured]
    if settings.CATALOG_HIDE_UNPRICED:
        products = [p for p in products if p.display_price is not None]
    # Colors, images, source links and empty-stock labels are only rendered for
    # the final featured cards, not for every candidate in the shortlist.
    decorate(products)
    by_category = {
        product.category_id: product
        for product in products
        if product.display_price is not None or (product.is_demo and settings.CATALOG_DEMO_ENABLED)
    }
    # A category may have real, priced source offers awaiting exact matching.
    # Reuse the aggregate to fetch at most one card per missing category.
    missing_ids = [
        representative
        for category_id, (_, representative) in unlinked_categories.items()
        if category_id not in by_category and representative is not None
    ]
    fallback_offers = (
        list(public_observed_offers(unlinked_only=True).filter(pk__in=missing_ids))
        if missing_ids else []
    )
    qualify_offer_images(fallback_offers)
    stale_before = now - timedelta(hours=settings.PRICE_MAX_AGE_HOURS)
    source_by_category = {}
    for offer in fallback_offers:
        offer.is_stale = offer.last_seen_at < stale_before
        source_by_category[offer.variant.category_id] = offer
    featured_items = []
    for category in categories:
        if category.pk in by_category:
            featured_items.append({"product": by_category[category.pk]})
        elif category.pk in source_by_category:
            featured_items.append({"offer": source_by_category[category.pk]})
    available_categories = [category for category in categories if category.display_count]
    return {
        "products": products,
        "categories": categories,
        "home_featured_items": featured_items,
        "quick_categories": available_categories[:4],
        "hero_categories": (available_categories or categories)[:3],
    }


@require_GET
@public_browse_cache
def home(request):
    return render(request, "web/home.html", cached_home_catalog(_build_home_catalog_context))


def _plain_digital_browse(query, data):
    category = data.get("category", "")
    if (
        query
        or data["sort"] != "relevance"
        or category == "clothing"
        or (not category and settings.CATALOG_CLOTHING_ENABLED)
    ):
        return False
    return not any(
        value is not None
        and (value is not False or name in BOOLEAN_FIELDS)
        and value != ""
        and value != []
        for name, value in data.items()
        if name not in {"category", "mode", "sort"}
    )


def _page_subset(items, count, number):
    paginator = Paginator(range(count), PAGE_SIZE)
    return Page(items, min(number, paginator.num_pages), paginator)


def _ranked_catalog_page(products, sources, request, sort):
    # Keep the existing canonical/source relevance priority. For an explicit
    # price/date sort, both kinds of cards must follow the same ordering.
    items = [*products, *sources]

    def amount(item):
        if isinstance(item, BaseProduct):
            return item.display_price
        if isinstance(item, ClothingGroup):
            return item.min_price if item.has_eligible_price else item.observed_price
        return item.price_toman

    if sort in {"price_asc", "price_desc"}:
        direction = 1 if sort == "price_asc" else -1
        items.sort(key=lambda item: (amount(item) is None, direction * (amount(item) or 0)))
    elif sort == "newest":
        items.sort(
            key=lambda item: (
                item.created_at if isinstance(item, BaseProduct)
                else max(option.offer.last_seen_at for option in item.options)
                if isinstance(item, ClothingGroup) else item.last_seen_at
            ),
            reverse=True,
        )
    paginator = Paginator(items, PAGE_SIZE)
    return paginator.get_page(
        combined_page_number(
            request.GET.get("page"),
            request.GET.get("source_group_page") or request.GET.get("offer_page"),
            len(products),
            len(sources),
        )
    )


def _digital_browse_data(request, form, data, *, unified=False):
    now = timezone.now()
    category = data.get("category", "")
    catalog_page = None
    if unified:
        catalog_page, base_items, source_items, base_count, source_count = browse_catalog_page(
            category,
            request.GET.get("page"),
            legacy_source_page=request.GET.get("source_group_page") or request.GET.get("offer_page"),
            now=now,
        )
        page = _page_subset(base_items, base_count, catalog_page.number)
        raw = display = _page_subset(source_items, source_count, catalog_page.number)
    else:
        page = browse_product_page(category, request.GET.get("page"), now=now)
        raw, display = browse_source_pages(
            category, request.GET.get("offer_page"), request.GET.get("source_group_page"), now=now
        )
    products = SearchResults(page.object_list, source_offers=raw.object_list)
    if catalog_page is not None:
        products.catalog_page = catalog_page
    products.source_offer_page = raw
    products.source_display_page = display
    products.display_product_page = page
    products.search_filters = {"category": category} if category else {}
    products.selected_color = ""
    products.requires_current_price = False
    products.color_is_preference = False
    products.model_label = ""
    products.query_without_budget = None
    qualify_offer_images(raw)
    if display is not raw:
        qualify_offer_images(display)
    decorate(page.object_list)
    return form, products, page


def search_data(request, category_slug=None, *, page_first=False, unified=False):
    params = request.GET.copy()
    if category_slug is not None:
        params["category"] = get_object_or_404(
            Category, catalog_categories(), slug=category_slug
        ).slug
    form = SearchForm(params)
    if not form.is_valid():
        return form, [], None
    data = form.cleaned_data.copy()
    query = data.pop("q", "")
    if page_first and _plain_digital_browse(query, data):
        return _digital_browse_data(request, form, data, unified=unified)
    data["sort"] = data["sort"] if params.get("sort") else None
    products = search_products(query, **data)
    selected_color = getattr(products, "selected_color", "") or normalize_color(data.get("color"))
    page = Paginator(products, 12).get_page(request.GET.get("page"))
    products.source_offer_page = Paginator(products.source_offers, 12).get_page(
        request.GET.get("offer_page")
    )
    group_options = {
        "sort": products.effective_sort,
        "require_current_price": products.requires_current_price,
    }
    products.source_display_groups = group_source_offers(products.source_offers, **group_options)
    filter_context = request.GET.copy()
    for field in ("offer", "page", "offer_page", "source_group_page"):
        filter_context.pop(field, None)
    if category_slug:
        filter_context["category"] = category_slug
    if selected_color:
        filter_context["color"] = selected_color
    query_string = filter_context.urlencode()
    for group in products.source_display_groups:
        if isinstance(group, ClothingGroup) and query_string:
            group.url += "&" + query_string
    products.display_products = group_verified_clothing(products, **group_options)
    if unified:
        catalog_page = _ranked_catalog_page(
            products.display_products, products.source_display_groups, request,
            products.effective_sort,
        )
        products.catalog_page = catalog_page
        base_items = [item for item in catalog_page if isinstance(item, BaseProduct)]
        source_items = [item for item in catalog_page if not isinstance(item, BaseProduct)]
        representatives = [
            item.representative if isinstance(item, ClothingGroup) else item
            for item in source_items
        ]
        page = _page_subset(base_items, len(products), catalog_page.number)
        products.display_product_page = _page_subset(
            base_items, len(products.display_products), catalog_page.number
        )
        products.source_offer_page = _page_subset(
            representatives, len(products.source_offers), catalog_page.number
        )
        products.source_display_page = _page_subset(
            source_items, len(products.source_display_groups), catalog_page.number
        )
    else:
        products.source_display_page = Paginator(products.source_display_groups, 12).get_page(
            request.GET.get("source_group_page") or request.GET.get("offer_page")
        )
        products.display_product_page = Paginator(products.display_products, 12).get_page(
            request.GET.get("page")
        )
    qualify_offer_images(products.source_offer_page)
    visible = {p.pk: p for p in [*page, *products.display_product_page, *products.alternatives]}
    for product in visible.values():
        product.selected_color = selected_color or getattr(product, "matched_search_color", "")
    decorate(visible.values())
    for product in visible.values():
        if product.selected_color:
            query_string = urlencode({"color": product.selected_color})
            product.detail_url = reverse("product", args=[product.pk]) + "?" + query_string
    return form, products, page


def search_filter_chips(form, products):
    filters = getattr(products, "search_filters", {})
    model = getattr(products, "model_label", "")
    if not form.is_valid() or not (form.cleaned_data["q"] or form.cleaned_data["query_overrides"]):
        return []
    editor_data = form.data.copy()
    for name, value in filters.items():
        editor_data[name] = value
    if model:
        editor_data["q"] = model
    editor = SearchForm(editor_data, auto_id="query-filter-%s")
    editor.fields["q"].label = "مدل"
    chips = []

    def add_chip(label, value, names):
        params = form.data.copy()
        for name, effective_value in filters.items():
            if name != "color" or not products.color_is_preference:
                params[name] = effective_value
        if products.query_without_budget is not None:
            params["q"] = products.query_without_budget
        for key in list(params):
            if key not in form.fields or key in names:
                params.pop(key)
        overrides = set(form.cleaned_data["query_overrides"]) | (set(names) - {"q"})
        params.setlist("query_overrides", sorted(overrides))
        chips.append(
            {
                "key": names[0],
                "label": label,
                "value": value,
                "fields": [editor[name] for name in names],
                "hidden": [(key, value) for key, values in params.lists() for value in values],
                "remove_url": reverse("search") + "?" + params.urlencode()
                if names != ("q",)
                else "",
            }
        )

    category_labels = dict(editor.fields["category"].choices)
    if model:
        add_chip("مدل", model, ("q",))
    for name in QUERY_FILTER_FIELDS:
        if name in {"min_price", "max_price"} or name not in filters:
            continue
        value = filters[name]
        label = editor.fields[name].label
        if name == "category":
            if value not in category_labels:
                continue
            value = category_labels[value]
        elif name == "in_stock":
            label, value = "موجودی", "فقط موجود"
        elif name == "sort":
            value = dict(editor.fields["sort"].choices).get(value, value)
        elif name in BOOLEAN_FIELDS:
            value = "دارد" if value else "ندارد"
        elif name == "color" and products.color_is_preference:
            label = "رنگ دلخواه"
        add_chip(label, value, (name,))
    lower, upper = filters.get("min_price"), filters.get("max_price")
    if lower is not None or upper is not None:
        if lower is None:
            price = f"تا {upper:,} تومان"
        elif upper is None:
            price = f"از {lower:,} تومان"
        else:
            price = f"{lower:,} تا {upper:,} تومان"
        add_chip("قیمت", price, ("min_price", "max_price"))
    return chips


def _search_facets(category_ids=()):
    # Facets depend on catalog visibility, not the user's query. Reuse the
    # same public metadata briefly across different searches.
    policy = (
        (
            tuple(sorted(category_ids)),
            settings.CATALOG_DEMO_ENABLED,
            settings.CATALOG_CLOTHING_ENABLED,
            settings.CATALOG_NETWORK_ENABLED,
            settings.CATALOG_CAMERA_ENABLED,
            settings.CATALOG_WATCH_MIN_PRICE_TOMAN,
            settings.CATALOG_CONSOLE_MIN_PRICE_TOMAN,
            settings.CATALOG_PHONE_MIN_PRICE_TOMAN,
            settings.CATALOG_AUDIO_MIN_PRICE_TOMAN,
            settings.CATALOG_HIDE_UNPRICED,
        )
    )
    key = "didar:search-facets:" + hashlib.sha256(repr(policy).encode()).hexdigest()
    timeout = settings.CATALOG_PUBLIC_CACHE_SECONDS
    if timeout and (facets := cache.get(key)) is not None:
        return facets
    brands = BaseProduct.objects.filter(public_catalog_products(), is_active=True)
    source_brands = public_observed_offers(unlinked_only=True)
    if category_ids:
        brands = brands.filter(category_id__in=category_ids)
        source_brands = source_brands.filter(variant__category_id__in=category_ids)
    brand_names = set(brands.order_by().values_list("brand", flat=True).distinct())
    brand_names.update(source_brands.order_by().values_list("variant__brand", flat=True).distinct())
    brand_labels = {}
    for brand in sorted(brand_names, key=lambda name: (name.casefold(), name)):
        key = normalize_search_brand(brand)
        if key not in UNKNOWN and key != "other":
            brand_labels.setdefault(key, brand.strip())
    variants = SourceVariant.objects.filter(
        is_current=True,
        page__source__enabled=True,
        page__source__store_id=OuterRef("pk"),
    )
    if category_ids:
        variants = variants.filter(category_id__in=category_ids)
    else:
        variants = variants.filter(catalog_categories("category__"))
    stores = list(
        Store.objects.filter(live_data(), is_active=True).filter(Exists(variants)).order_by("name")
    )
    facets = brand_labels, stores
    if timeout:
        cache.set(key, facets, timeout)
    return facets


@require_GET
@public_browse_cache(include_queries=True)
def search(request, category_slug=None):
    form, products, page = search_data(request, category_slug, page_first=True, unified=True)
    current_category = Category.objects.filter(
        catalog_categories(), slug=category_slug or request.GET.get("category", "")
    ).first()
    # A natural-language or model query can already establish the category
    # even though the visitor did not select one in the form.
    category_ids = (current_category.pk,) if current_category else ()
    if not category_ids:
        inferred = getattr(products, "search_filters", {}).get("category")
        if inferred:
            category_ids = tuple(
                Category.objects.filter(catalog_categories(), slug=inferred).values_list(
                    "pk", flat=True
                )
            )
        elif page is not None and request.GET.get("q", "").strip():
            category_ids = tuple(sorted(
                {product.category_id for product in products}
                | {offer.variant.category_id for offer in products.source_offers}
            ))
    brand_labels, category_stores = _search_facets(category_ids)
    brands = list(brand_labels.values())
    selected_brand = (form["brand"].value() or "").strip()
    selected_key = normalize_search_brand(selected_brand)
    selected_brand = brand_labels.get(selected_key, selected_brand)
    # Preserve a user's explicit bookmarked filter even if it is not a facet.
    brand_options = brands
    if selected_brand and selected_key not in brand_labels:
        brand_options = [selected_brand, *brands]
    technical_names = {"ram_gb", "storage_gb", "screen_inches", "connectivity", "edition"}
    if current_category:
        technical_names = set(search_registry().get(current_category.slug, ()))
        technical_names.add("color")
        if current_category.slug == "clothing":
            technical_names.update(CLOTHING_ATTRIBUTES)
    technical_fields = [form[name] for name in form.fields if name in technical_names]
    result_count = products.display_product_page.paginator.count if page is not None else 0
    source_count = products.source_offer_page.paginator.count if page is not None else 0
    source_display_count = products.source_display_page.paginator.count if page is not None else 0
    catalog_page = getattr(products, "catalog_page", None)
    catalog_cards = [
        {
            "kind": "product" if isinstance(item, BaseProduct)
            else "clothing" if isinstance(item, ClothingGroup) else "offer",
            "item": item,
        }
        for item in (catalog_page or ())
    ]
    return render(
        request,
        "web/search.html",
        {
            "form": form,
            "effective_sort": getattr(products, "effective_sort", "relevance"),
            "has_ratings": any(getattr(p, "rating_count", 0) for p in products),
            "page_obj": getattr(products, "display_product_page", page),
            "catalog_page": catalog_page,
            "catalog_cards": catalog_cards,
            "result_count": result_count,
            "total_result_count": (page.paginator.count if page is not None else 0) + source_count,
            "source_offer_page": getattr(products, "source_offer_page", None),
            "source_display_page": getattr(products, "source_display_page", None),
            "source_display_count": source_display_count,
            "display_total_result_count": result_count + source_display_count,
            "model_query": getattr(products, "model_query", False),
            "alternatives": getattr(products, "alternatives", []),
            "current_category": current_category,
            "brands": brands,
            "brand_options": brand_options,
            "selected_brand": selected_brand,
            "technical_fields": technical_fields,
            "query_filter_chips": search_filter_chips(form, products),
            "category_stores": category_stores,
        },
        status=200 if page is not None else 400,
    )


def history_chart(rows):
    valid = [row for row in rows if row.get("price") is not None]
    if not valid:
        return None
    values = [int(row["price"]) for row in valid]
    low, high = min(values), max(values)
    spread = high - low or max(high * 0.05, 1)
    points = []
    for index, value in enumerate(values):
        x = 30 + index * 740 / max(len(values) - 1, 1)
        y = 155 - (value - low) * 110 / spread if high != low else 100
        points.append(f"{x:.1f},{y:.1f}")
    return {
        "points": " ".join(points),
        "first": str(valid[0]["day"]),
        "last": str(valid[-1]["day"]),
        "min": low,
        "max": high,
        "count": len(valid),
        "last_point": points[-1].split(","),
    }


@require_GET
def product_detail(request, pk):
    product = (
        BaseProduct.objects.filter(live_products(), pk=pk, is_active=True)
        .select_related("category", "family")
        .first()
    )
    if product is None:
        return render(request, "404.html", status=404)
    rating = product.ratings.aggregate(average=Avg("score"), count=Count("pk"))
    own_rating = (
        product.ratings.filter(user=request.user).values_list("score", flat=True).first()
        if request.user.is_authenticated
        else None
    )
    form = OfferFilterForm(request.GET)
    valid = form.is_valid()
    filters = form.cleaned_data if valid else {}
    filters = {**filters, "registration": filters.get("registration") or None}
    # One validated observation cohort supplies prices, store counts, color
    # options and quality warnings. Keep implicit comparison defaults separate
    # from the broader observed listing, and apply color to the same records.
    quote_filters = {
        key: filters[key] for key in filters if key != "color" and request.GET.get(key)
    }
    all_quotes = (
        observed_price_quotes([product], **quote_filters).get(product.pk, []) if valid else []
    )
    if valid and not request.GET and not all_quotes:
        # A newer source revision may have lost a required identity field. Do
        # not publish an empty comparison page or falsely reattach its price.
        replacement = replacement_source_offer(product)
        if replacement is not None:
            return redirect("offer", pk=replacement.pk)
        if settings.CATALOG_HIDE_UNPRICED:
            return render(request, "404.html", status=404)
    selected_color = filters.get("color", "")
    quotes = [
        offer
        for offer in all_quotes
        if not selected_color or color_matches(offer.color, selected_color)
    ]
    eligible_all_colors = (
        eligible_observed_quotes(product, all_quotes, **{**filters, "color": ""}) if valid else []
    )
    summary = summarize_offer_rows(
        offer
        for offer in eligible_all_colors
        if not selected_color or color_matches(offer.color, selected_color)
    )
    offers = summary["offers"]
    display_summary = summary
    registration_required = requires_registration(product)
    registration_unconfirmed = False
    other_registration_offers = []
    other_registration_stores = []
    if (
        valid
        and registration_required
        and not exact_registration(product)
        and not filters.get("registration")
    ):
        other_registration_offers = [
            offer
            for offer in eligible_observed_quotes(
                product, quotes, **{**filters, "registration": "any"}
            )
            if offer.registration != "registered"
        ]
        other_registration_stores = [
            {"seller__name": name}
            for name in sorted({offer.seller.name for offer in other_registration_offers})
        ]
        if summary["min_price"] is None and other_registration_offers:
            display_summary = summarize_offer_rows(other_registration_offers)
            registration_unconfirmed = True
    headline_offer = display_summary["offers"][0] if display_summary["offers"] else None
    observed_summary = observed_price_summary(quotes)
    observed_headline = observed_summary.get("preferred_offer") if headline_offer is None else None
    shown_ids = {offer.pk for offer in offers} | {offer.pk for offer in other_registration_offers}
    observed_offers = [offer for offer in quotes if offer.pk not in shown_ids]
    visible_offers = [*offers, *other_registration_offers, *observed_offers]
    visible_sellers = {(offer.seller_id, offer.display_seller) for offer in visible_offers}
    headline_offer = headline_offer or observed_headline
    qualify_offer_images(quotes)
    attach_product_color_display(
        product, quotes, requested_color=filters.get("color", ""), priced_offer=headline_offer
    )
    history = price_history(product, known_visible=True, **filters) if valid else []
    if valid:
        record_interaction(request, product, "view")
    color_members = scoped_compatible_variants([product.pk], visible_categories=True)
    color_membership = (
        compatible_authenticity()
        if color_members is None else Q(variant_id__in=[pk for pk, _ in color_members])
    )
    colors = list(
        Offer.objects.filter(
            live_offers(apply_price_floor=False),
            public_offer_price_scope(),
            color_membership,
            variant__product=product,
            variant__is_current=True,
            variant__page__source__enabled=True,
            variant__page__source__store__is_active=True,
            seller__is_active=True,
        )
        .exclude(color="")
        .values_list("color", flat=True)
        .distinct()
    )
    colors = sorted(
        {normalize_color(color) for color in [*colors, *(offer.color for offer in quotes)]} - {""}
    )
    if (
        product.category.slug == "clothing"
        and product.attributes.get("identity_contract") == "exact-v2"
    ):
        colors = [
            color
            for color in colors
            if color == normalize_color(product.attributes.get("colorway"))
        ]
    color_options = (
        product_color_options(product, colors, filters, request.GET, offers=eligible_all_colors)
        if valid
        else []
    )
    if settings.CATALOG_HIDE_UNPRICED:
        color_options = [option for option in color_options if option.get("price") is not None]
    siblings = BaseProduct.objects.filter(
        public_catalog_products(), is_active=True, category=product.category
    ).exclude(pk=product.pk)
    if product.family_id:
        siblings = siblings.filter(family=product.family)
    else:
        siblings = siblings.filter(brand=product.brand)
    return render(
        request,
        "web/product.html",
        {
            "product": product,
            "rating": rating,
            "own_rating": own_rating,
            "specs": product_rows(product),
            "use_visit_form": request.is_secure() or not settings.CSRF_COOKIE_SECURE,
            "summary": summary,
            "display_summary": display_summary,
            "price_source": offer_source(headline_offer) if headline_offer else None,
            "registration_unconfirmed": registration_unconfirmed,
            "registration_required": registration_required,
            "observed_headline": observed_headline,
            "visible_seller_count": len(visible_sellers),
            "visible_site_count": len({site_id for site_id, _ in visible_sellers}),
            "observed_offers": observed_offers,
            "offers": offers,
            "other_registration_offers": other_registration_offers,
            "other_registration_stores": other_registration_stores,
            "offer_form": form,
            "colors": colors,
            "color_options": color_options,
            "history": history,
            "chart": history_chart(history),
            "anomalies": price_anomalies(product, **filters, offers=offers) if valid else [],
            "related": [
                p
                for p in decorate(list(siblings[:4]))
                if not settings.CATALOG_HIDE_UNPRICED or p.display_price is not None
            ],
            "family_variants": family_variants(
                product, filters=filters, explicit_filters=request.GET, valid=valid
            ),
            "report_form": ReportForm(initial={"product": product.pk}),
        },
        status=200 if valid else 400,
    )


@require_POST
@login_required
def rate_product(request, pk):
    product = get_object_or_404(
        BaseProduct.objects.filter(public_catalog_products()), pk=pk, is_active=True, is_demo=False
    )
    try:
        score = int(request.POST.get("score", ""))
    except (TypeError, ValueError):
        return JsonResponse({"error": "invalid_score"}, status=400)
    if score not in range(1, 6):
        return JsonResponse({"error": "invalid_score"}, status=400)
    ProductRating.objects.update_or_create(
        product=product, user=request.user, defaults={"score": score}
    )
    from web.browse_cache import _browse_cache

    _browse_cache.clear()
    return redirect(reverse("product", args=[product.pk]) + "#rating")


@require_GET
def compare(request):
    raw = request.GET.get("ids", "")
    error = ""
    products = []
    if raw:
        try:
            parts = raw.split(",")
            if any(not value.isascii() or not value.isdigit() or int(value) < 1 for value in parts):
                raise ValueError
            ids = list(dict.fromkeys(int(value) for value in parts))
            if len(parts) > 4 or len(ids) > 4:
                error = "حداکثر چهار محصول را می‌توان مقایسه کرد."
            elif len(ids) < 2:
                error = "برای مقایسه دست‌کم دو محصول انتخاب کنید."
            else:
                found = BaseProduct.objects.filter(
                    public_catalog_products(), pk__in=ids, is_active=True
                ).select_related("category")
                by_id = {product.pk: product for product in found}
                if len(by_id) != len(ids):
                    error = "یکی از محصولات پیدا نشد یا دیگر فعال نیست."
                else:
                    products = [by_id[pk] for pk in ids]
                    if len({product.category_id for product in products}) != 1:
                        error = "فقط محصولات یک دسته را می‌توان با هم مقایسه کرد."
        except (ValueError, TypeError):
            error = "شناسه‌های مقایسه معتبر نیستند."
    if error:
        products = []
    rows = []
    question = request.GET.get("question", "").strip()
    question_status = ""
    missing_requested = False
    suggestions = []
    complete_count = 0
    eligible_count = 0
    if products:
        decorate(products)
        labels = PROFILES.get(products[0].category.slug, {}).get("labels", {})
        keys = list(
            dict.fromkeys(
                key
                for product in products
                for key in product.attributes
                if key in labels and key not in INTERNAL_SPEC_FIELDS
            )
        )
        rows = [
            {
                "key": key,
                "label": labels.get(key, key),
                "values": [product.attributes.get(key, "—") for product in products],
                "different": len({str(product.attributes.get(key, "—")) for product in products})
                > 1,
                "kind": "spec",
            }
            for key in keys
        ]
        metadata = [
            ("price", "قیمت", [p.display_price for p in products], "price"),
            ("store_count", "تعداد فروشگاه", [p.display_store_count for p in products], "spec"),
            ("brand", "برند", [p.brand for p in products], "spec"),
            ("model", "مدل", [p.model for p in products], "spec"),
        ]
        metadata_rows = [
            {
                "key": key,
                "label": label,
                "values": values,
                "different": len({str(value) for value in values}) > 1,
                "kind": kind,
                "metadata": True,
            }
            for key, label, values, kind in metadata
        ]
        rows = metadata_rows + rows
        complete_count = len(rows)
        available = {
            row["key"]: row
            for row in rows
            if any(useful_spec(row["label"], value) for value in row["values"])
        }
        # Quick suggestions use real fields available on these particular products.
        suggestions = [
            row["label"]
            for row in rows
            if row["key"] in available and row["key"] not in {"brand", "model", "store_count"}
        ][:4]
        if question:
            if len(question) > 200:
                question_status = "too_long"
                rows = []
            else:
                ratings = {
                    row["product_id"]: row
                    for row in ProductRating.objects.filter(product_id__in=[p.pk for p in products])
                    .values("product_id")
                    .annotate(average=Avg("score"), count=Count("pk"))
                }
                if ratings:
                    values = [
                        f"{ratings[p.pk]['average']:.1f} / 5" if p.pk in ratings else "—"
                        for p in products
                    ]
                    available["rating"] = {
                        "key": "rating",
                        "label": "امتیاز کاربران",
                        "values": values,
                        "different": len(set(values)) > 1,
                        "kind": "spec",
                    }
                intent = interpret_comparison(
                    question,
                    products[0].category.slug,
                    {
                        key: {
                            "label": row["label"],
                            "recorded_for": sum(
                                useful_spec(row["label"], value) for value in row["values"]
                            ),
                        }
                        for key, row in available.items()
                    },
                )
                eligible_count = len(available)
                if intent:
                    rows = [available[key] for key in intent["fields"] if key in available]
                    for row in rows:
                        row["values"] = [
                            value if useful_spec(row["label"], value) else None
                            for value in row["values"]
                        ]
                        row["different"] = len({str(value) for value in row["values"]}) > 1
                    missing_requested = intent["missing_requested"]
                    question_status = "focused" if rows else "unsupported"
                else:
                    rows = []
                    question_status = "unavailable"
    return render(
        request,
        "web/compare.html",
        {
            "products": products,
            "rows": rows,
            "error": error,
            "compare_ids": ",".join(str(product.pk) for product in products),
            "question": question[:200],
            "question_status": question_status,
            "missing_requested": missing_requested,
            "suggestions": suggestions,
            "complete_count": complete_count,
            "eligible_count": eligible_count,
        },
        status=400 if error else 200,
    )


@require_GET
def store_detail(request, slug):
    from catalog.services.observed_pricing import public_observed_offers

    store = get_object_or_404(Store.objects.filter(live_data()), slug=slug, is_active=True)
    products = (
        BaseProduct.objects.filter(
            public_catalog_products(),
            variants__category__in=Category.objects.filter(catalog_categories()),
            is_active=True,
            variants__is_current=True,
            variants__offers__seller=store,
        )
        .select_related("category")
        .distinct()
        .order_by("title")
    )
    page = Paginator(products, 12).get_page(request.GET.get("page"))
    decorate(page.object_list)
    pending_count = (
        public_observed_offers(unlinked_only=True, include_unpriced=True)
        .filter(
            variant__page__source__store=store,
            variant__status__in=["review", "unmatched"],
        )
        .values("variant__page_id")
        .order_by()
        .distinct()
        .count()
    )
    observed_offers = (
        public_observed_offers()
        .filter(Q(seller=store) | Q(variant__page__source__store=store))
        .order_by("-last_seen_at", "pk")
    )
    offer_page = Paginator(observed_offers, 24).get_page(request.GET.get("offer_page"))
    qualify_offer_images(offer_page.object_list)
    stale_before = timezone.now() - timedelta(hours=settings.PRICE_MAX_AGE_HOURS)
    for offer in offer_page:
        offer.is_stale = offer.last_seen_at < stale_before
        offer.match_confirmed = bool(offer.variant.product_id)
    return render(
        request,
        "web/store.html",
        {
            "store": store,
            "page_obj": page,
            "offer_page_obj": offer_page,
            "report_form": ReportForm(initial={"store": store.pk}),
            "pending_count": pending_count,
        },
    )


@require_POST
def submit_report(request):
    form = ReportForm(request.POST)
    if form.is_valid():
        report = Report.objects.create(**form.cleaned_data)
        messages.success(request, "گزارش شما ثبت شد و در صف بررسی قرار گرفت.")
        if report.product_id:
            return redirect("product", pk=report.product_id)
        return redirect("store", slug=report.store.slug)
    return render(request, "web/report.html", {"form": form}, status=400)


@require_POST
def visit_offer(request, pk):
    from ingestion.http import CrawlError, validate_source_url

    offer = public_observed_offer(pk)
    if offer is None:
        raise Http404
    if (
        offer.seller.is_demo
        or offer.variant.page.source.store.is_demo
        or (offer.variant.product_id and offer.variant.product.is_demo)
    ):
        return redirect("offer", pk=offer.pk)
    url = safe_http_url(offer.variant.page.url)
    if not url:
        raise Http404("نشانی فروشگاه معتبر نیست.")
    try:
        validate_source_url(offer.variant.page.source, url, resolve=False)
    except CrawlError as exc:
        raise Http404("نشانی پیشنهاد با منبع فروشگاه مطابقت ندارد.") from exc
    if offer.variant.product_id:
        record_interaction(request, offer.variant.product, "click")
    return HttpResponseRedirect(url)


@require_GET
def clothing_group_detail(request, page_id, seller_id):
    now = timezone.now()
    offers = public_observed_offers(now=now, include_unpriced=True).filter(
        variant__category__slug="clothing", variant__page_id=page_id, seller_id=seller_id
    )
    # A public listing is established by a current recorded positive price.
    # Its other real options remain visible even if unpriced or no longer available.
    options = list(offers.order_by("pk"))
    qualify_offer_images(options)
    if not options:
        raise Http404
    selection = request.GET.get("offer")
    if selection is None:
        selected_offer = build_clothing_group(options, now=now).representative
    else:
        selected_offer = next((offer for offer in options if str(offer.pk) == selection), None)
        if selected_offer is None:
            raise Http404
    options = [offer for offer in options if offer.merchant_name == selected_offer.merchant_name]
    if not any(offer.price_toman and offer.price_toman > 0 for offer in options):
        raise Http404
    group = build_clothing_group(options, now=now)
    selection = str(selected_offer.pk)
    selected = next((option for option in group.options if str(option.offer.pk) == selection), None)
    if selected is None:
        raise Http404
    offer = selected.offer
    variant = offer.variant
    labels = PROFILES["clothing"]["labels"]
    specs = [
        (label, value)
        for label, value in (("برند", variant.brand), ("مدل", variant.model))
        if value
    ]
    if isinstance(variant.attributes, dict):
        specs.extend(
            (labels[key], value)
            for key, value in variant.attributes.items()
            if key in labels and key != "size"
        )
    is_demo_offer = (
        offer.seller.is_demo
        or variant.page.source.store.is_demo
        or bool(variant.product_id and variant.product.is_demo)
    )
    return render(
        request,
        "web/clothing_group.html",
        {
            "group": group,
            "selected_offer": offer,
            "selected_option": selected,
            "options": group.options,
            "offer_title": variant.title or group.title,
            "specs": specs,
            "is_demo_offer": is_demo_offer,
            "source_url": "" if is_demo_offer else source_product_url(variant.page),
        },
    )


@require_GET
def offer_detail(request, pk):
    offer = public_observed_offer(pk)
    if offer is None:
        raise Http404
    if offer.pk != pk:
        return redirect("offer", pk=offer.pk)
    qualify_offer_images([offer])
    variant = offer.variant
    attributes = variant.attributes if isinstance(variant.attributes, dict) else {}
    labels = PROFILES.get(variant.category.slug, {}).get("labels", {})
    specs = [
        (label, value)
        for label, value in (("برند", variant.brand), ("مدل", variant.model))
        if value
    ]
    # Extraction provenance and conflict structures belong to the review desk,
    # not the shopper's technical specification table.
    specs.extend(
        (labels[key], value)
        for key, value in attributes.items()
        if key in labels and key not in INTERNAL_SPEC_FIELDS and useful_spec(labels[key], value)
    )
    observation = (
        offer.observations.filter(snapshot__isnull=False)
        .select_related("snapshot")
        .order_by("-observed_at", "-pk")
        .first()
    )
    raw = observation.snapshot.raw_data if observation else {}
    evidence = raw.get("_retailer_evidence", {}) if isinstance(raw, dict) else {}
    properties = evidence.get("properties", []) if isinstance(evidence, dict) else []
    source_specs = []
    if isinstance(properties, list):
        source_specs = list(
            dict.fromkeys(
                (row["label"], str(row["value"]))
                for row in properties
                if isinstance(row, dict)
                and isinstance(row.get("label"), str)
                and row["label"].strip()
                and isinstance(row.get("value"), (str, int, float, bool))
                and str(row["value"]).strip()
                and useful_spec(row["label"], row["value"])
            )
        )
    offer.is_stale = offer.last_seen_at < timezone.now() - timedelta(
        hours=settings.PRICE_MAX_AGE_HOURS
    )
    offer.match_confirmed = bool(variant.product_id)
    is_demo_offer = (
        offer.seller.is_demo
        or variant.page.source.store.is_demo
        or bool(variant.product_id and variant.product.is_demo)
    )
    history = offer_price_history(offer)
    return render(
        request,
        "web/offer.html",
        {
            "offer": offer,
            "product": variant.product,
            "offer_title": variant.title or variant.page.title,
            "specs": specs,
            "source_specs": source_specs,
            "history": history,
            "chart": history_chart(history),
            "is_demo_offer": is_demo_offer,
            "use_visit_form": request.is_secure() or not settings.CSRF_COOKIE_SECURE,
            "source_url": "" if is_demo_offer else source_product_url(variant.page),
            "family_variants": source_variant_options(offer),
            "clothing_group_url": (
                reverse("clothing_group", args=[variant.page_id, offer.seller_id])
                + f"?offer={offer.pk}"
                if variant.category.slug == "clothing"
                else ""
            ),
        },
    )


@require_GET
@staff_required
def operations(request):
    reviews = (
        ReviewTask.objects.filter(
            live_data("variant__page__source__store__"),
            status__in=["pending", "deferred"],
            variant__is_current=True,
            variant__page__source__enabled=True,
            variant__page__source__store__is_active=True,
        )
        .select_related("variant__category", "variant__page__source__store", "suggested_product")
        .order_by("created_at", "pk")
    )
    queue_form = ReviewQueueForm(request.GET)
    valid = queue_form.is_valid()
    data = queue_form.cleaned_data if valid else {}
    filtered = reviews if valid else reviews.none()
    if data.get("status") != "all":
        filtered = filtered.filter(status=data.get("status", "pending"))
    if data.get("category"):
        filtered = filtered.filter(variant__category=data["category"])
    if data.get("source"):
        filtered = filtered.filter(variant__page__source=data["source"])
    if data.get("q"):
        filtered = filtered.filter(
            Q(variant__title__icontains=data["q"])
            | Q(variant__model__icontains=data["q"])
            | Q(reason__icontains=data["q"])
        )
    review_page = Paginator(filtered, 12).get_page(request.GET.get("page"))
    products = BaseProduct.objects.filter(live_data(), is_active=True).order_by("title", "pk")
    stats = {
        "products": products.count(),
        "variants": SourceVariant.objects.filter(is_current=True).count(),
        "reviews": reviews.filter(status="pending").count(),
        "deferred": reviews.filter(status="deferred").count(),
        "reports": Report.objects.filter(status="new").count(),
        "sources": Source.objects.filter(enabled=True).count(),
        "views": InteractionEvent.objects.filter(kind="view").count(),
        "clicks": InteractionEvent.objects.filter(kind="click").count(),
    }
    return render(
        request,
        "web/operations.html",
        {
            "stats": stats,
            "review_page": review_page,
            "queue_form": queue_form,
            "reports": Report.objects.filter(status="new")
            .select_related("product", "store")
            .order_by("created_at")[:30],
            "runs": CrawlRun.objects.select_related("source__store").order_by("-started_at")[:10],
            "discovery_runs": MerchantDiscoveryRun.objects.order_by("-pk")[:5],
            "decisions": MatchDecision.objects.filter(live_data("variant__page__source__store__"))
            .select_related("variant", "product", "actor")
            .order_by("-created_at")[:15],
            "model_runs": ModelRun.objects.order_by("-created_at")[:3],
            "all_products": products.only("pk", "title", "is_demo"),
            "category_stats": Category.objects.annotate(product_count=Count("products")),
            "crawl_health": crawl_health(),
        },
        status=200 if valid else 400,
    )


@require_POST
@staff_required
def merge(request):
    from matching.services import merge_products

    try:
        visible_products = BaseProduct.objects.filter(live_data(), is_active=True)
        source = get_object_or_404(visible_products, pk=request.POST.get("source"))
        target = get_object_or_404(visible_products, pk=request.POST.get("target"))
        if source.pk == target.pk:
            raise ValueError("مبدأ و مقصد ادغام باید متفاوت باشند.")
        merge_products(source, target, actor=request.user)
        messages.success(request, "ادغام ثبت شد. تاریخچهٔ تصمیم‌ها در دسترس است.")
    except (ValidationError, ValueError, TypeError) as exc:
        messages.error(request, "ادغام انجام نشد: " + str(exc))
    return redirect("operations")


@require_POST
@staff_required
def resolve_report(request, pk):
    resolution = request.POST.get("resolution", "").strip()
    status = request.POST.get("status", "resolved")
    if len(resolution) < 5 or len(resolution) > 2000 or status not in {"resolved", "dismissed"}:
        return render(
            request,
            "web/action_error.html",
            {"error": "نتیجهٔ رسیدگی باید بین ۵ و ۲۰۰۰ نویسه باشد و وضعیت معتبر انتخاب شود."},
            status=400,
        )
    with transaction.atomic():
        report = get_object_or_404(Report.objects.select_for_update(), pk=pk)
        if report.status != "new":
            messages.info(request, "این گزارش قبلاً رسیدگی شده است.")
        else:
            report.status, report.resolution, report.resolved_at = (
                status,
                resolution,
                timezone.now(),
            )
            report.save(update_fields=["status", "resolution", "resolved_at"])
            messages.success(request, "نتیجهٔ رسیدگی به گزارش ثبت شد.")
    return redirect("operations")


def serialize_product(product):
    """Serialize a product after its filtered price display has been prepared."""
    return {
        "id": product.pk,
        "title": product.title,
        "brand": product.brand,
        "model": product.model,
        "category": product.category.slug,
        "min_price": product.min_price,
        "display_price": product.display_price,
        "display_price_kind": "observed" if product.price_is_observed else "comparable",
        "display_offer": serialize_observed_offer(product.display_offer)
        if product.display_offer
        else None,
        "observed_offer_count": product.observed_summary["offer_count"],
        "observed_store_count": product.observed_summary["store_count"],
        "registration_unconfirmed": getattr(product, "registration_unconfirmed", False),
        "store_count": product.store_count,
        "average_rating": getattr(product, "average_rating", None),
        "rating_count": getattr(product, "rating_count", 0),
        "is_demo": product.is_demo,
        "image_url": safe_http_url(getattr(product, "display_image_url", product.image_url)),
        "display_image_url": display_image_url(
            getattr(product, "display_image_url", product.image_url)
        ),
        "image_color_confirmed": getattr(product, "display_image_confirmed", False),
        "price_color": getattr(product, "display_price_color", ""),
        "selected_color": getattr(product, "selected_color", ""),
        "url": getattr(product, "detail_url", reverse("product", args=[product.pk])),
    }


def serialize_observed_offer(offer):
    return {
        "id": offer.pk,
        "store": offer.display_seller,
        "platform": offer.seller.name,
        "store_slug": offer.seller.slug,
        "source_title": offer.variant.title,
        "image_url": safe_http_url(offer.variant.image_url),
        "display_image_url": display_image_url(offer.variant.image_url),
        "image_color_confirmed": image_color_confirmed(offer),
        "source_url": source_product_url(offer.variant.page),
        "url": reverse("offer", args=[offer.pk]),
        "price": offer.price_toman,
        "currency": "IRT",
        "shipping": offer.shipping_toman,
        "color": offer.color,
        "condition": offer.public_condition,
        "registration": offer.public_registration,
        "registration_assumed": offer.registration_assumed,
        "price_kind": offer.price_kind,
        "availability": offer.availability,
        "last_seen_at": offer.last_seen_at.isoformat(),
        "match_confirmed": offer.match_confirmed,
        "is_stale": offer.is_stale,
        "default_comparison_eligible": offer.comparison_eligible,
        "is_demo": bool(
            offer.seller.is_demo
            or offer.variant.page.source.store.is_demo
            or (offer.variant.product and offer.variant.product.is_demo)
        ),
    }


def serialize_source_group(item):
    if not isinstance(item, ClothingGroup):
        return {"is_clothing_group": False, "representative": serialize_observed_offer(item)}
    return {
        "is_clothing_group": True,
        "page_id": item.page_id,
        "seller_id": item.seller_id,
        "title": item.title,
        "url": item.url,
        "representative": serialize_observed_offer(item.representative),
        "sizes": item.sizes,
        "colors": item.colors,
        "available_sizes": item.available_sizes,
        "available_colors": item.available_colors,
        "has_eligible_price": item.has_eligible_price,
        "min_price": item.min_price,
        "max_price": item.max_price,
        "observed_price": item.observed_price,
        "offer_count": item.offer_count,
        "variants": [
            {
                **serialize_observed_offer(option.offer),
                "size": option.size,
                "effective_availability": option.availability,
                "eligible": option.eligible,
                "can_visit": option.can_visit,
            }
            for option in item.options
        ],
    }


@require_GET
def api_search(request):
    form, products, page = search_data(request, page_first=True)
    if page is None:
        return JsonResponse(
            {"error": "invalid_filters", "details": form.errors.get_json_data()}, status=400
        )
    items = list(page)
    # The ranking scan deliberately leaves digital merchant pages unloaded.
    # Fetch only relations needed to serialize the two paginated offer lists.
    source_items = list(products.source_offer_page)
    source_items.extend(
        item for item in products.source_display_page if not isinstance(item, ClothingGroup)
    )
    prefetch_related_objects(source_items, "variant__page__source__store")
    return JsonResponse(
        {
            "count": page.paginator.count,
            "sort": products.effective_sort,
            "page": page.number,
            "pages": page.paginator.num_pages,
            "results": [serialize_product(product) for product in items],
            "model_query": products.model_query,
            "total_count": page.paginator.count + products.source_offer_page.paginator.count,
            "source_offer_count": products.source_offer_page.paginator.count,
            "source_offer_page": products.source_offer_page.number,
            "source_offer_pages": products.source_offer_page.paginator.num_pages,
            "source_offers": [serialize_observed_offer(o) for o in products.source_offer_page],
            "source_group_count": products.source_display_page.paginator.count,
            "source_group_page": products.source_display_page.number,
            "source_group_pages": products.source_display_page.paginator.num_pages,
            "source_groups": [serialize_source_group(g) for g in products.source_display_page],
            "alternatives": [serialize_product(product) for product in products.alternatives],
        },
        json_dumps_params={"ensure_ascii": False},
    )


@require_GET
def api_product(request, pk):
    product = (
        BaseProduct.objects.select_related("category")
        .filter(live_products(), pk=pk, is_active=True)
        .first()
    )
    if product is None:
        return JsonResponse({"error": "product_not_found"}, status=404)
    form = OfferFilterForm(request.GET)
    if not form.is_valid():
        return JsonResponse(
            {"error": "invalid_filters", "details": form.errors.get_json_data()}, status=400
        )
    filters = form.cleaned_data
    filters["registration"] = filters.get("registration") or None
    quote_filters = {key: filters[key] for key in filters if request.GET.get(key)}
    quotes = observed_price_quotes([product], **quote_filters).get(product.pk, [])
    if settings.CATALOG_HIDE_UNPRICED and not request.GET and not quotes:
        return JsonResponse({"error": "product_not_found"}, status=404)
    summary = summarize_offer_rows(eligible_observed_quotes(product, quotes, **filters))
    attach_price_display(product, quotes, summary=summary)
    attach_product_color_display(
        product,
        quotes,
        requested_color=filters.get("color", ""),
        priced_offer=product.display_offer,
    )
    data = serialize_product(product)
    data["observed_offers"] = [serialize_observed_offer(offer) for offer in quotes]
    data["attributes"] = product.attributes
    data["description"] = product.description
    data["variants"] = family_variants(product, filters=filters, explicit_filters=request.GET)
    data["offers"] = [
        {
            "id": offer.pk,
            "store": offer.display_seller,
            "platform": offer.seller.name,
            "store_slug": offer.seller.slug,
            "source_url": source_product_url(offer.variant.page),
            "price": offer.price_toman,
            "currency": "IRT",
            "shipping": offer.shipping_toman,
            "color": offer.color,
            "condition": offer.public_condition,
            "registration": offer.public_registration,
            "registration_assumed": offer.registration_assumed,
            "last_seen_at": offer.last_seen_at.isoformat(),
            "is_demo": offer.seller.is_demo or product.is_demo,
        }
        for offer in summary["offers"]
    ]
    return JsonResponse(data, json_dumps_params={"ensure_ascii": False})


@require_GET
def api_history(request, pk):
    product = BaseProduct.objects.filter(live_products(), pk=pk, is_active=True).first()
    if product is None:
        return JsonResponse({"error": "product_not_found"}, status=404)
    form = OfferFilterForm(request.GET)
    if not form.is_valid():
        return JsonResponse(
            {"error": "invalid_filters", "details": form.errors.get_json_data()}, status=400
        )
    filters = form.cleaned_data
    filters["registration"] = filters.get("registration") or None
    return JsonResponse(
        {
            "product_id": product.pk,
            "currency": "IRT",
            "is_demo": product.is_demo,
            "history": price_history(product, known_visible=True, **filters),
        },
        json_dumps_params={"ensure_ascii": False},
    )


@require_GET
def health(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception:
        return JsonResponse({"status": "unavailable", "database": "unavailable"}, status=503)
    return JsonResponse({"status": "ok", "database": "ok"})
