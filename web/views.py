from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.db.models import Count, Q
from django.http import Http404, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from catalog.models import (
    BaseProduct,
    Category,
    CrawlRun,
    InteractionEvent,
    MatchDecision,
    MerchantDiscoveryRun,
    ModelRun,
    Offer,
    Report,
    ReviewTask,
    Source,
    SourceVariant,
    Store,
)
from catalog.profiles import PROFILES
from catalog.services.pricing import (
    catalog_price_summaries,
    catalog_sellers,
    eligible_offers,
    price_anomalies,
    price_history,
    price_summary,
    requires_registration,
)
from catalog.services.search import record_interaction, search_products
from catalog.services.visibility import compatible_authenticity, live_data, live_offers
from ingestion.monitoring import crawl_health
from web.forms import OfferFilterForm, ReportForm, SearchForm
from web.url_safety import safe_http_url, source_product_url


def staff_required(view):
    @login_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_staff:
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapped


def product_rows(product):
    labels = PROFILES.get(product.category.slug, {}).get("labels", {})
    return [(labels.get(key, key), value) for key, value in product.attributes.items()]


def decorate(products):
    sellers = catalog_sellers(products)
    summaries = catalog_price_summaries([p for p in products if not hasattr(p, "min_price")])
    availability = {}
    source_links = {}
    offers_by_id = {}
    for offer in (
        Offer.objects.filter(
            live_offers(),
            compatible_authenticity(),
            variant__product_id__in=[p.pk for p in products],
            variant__is_current=True,
            variant__page__source__enabled=True,
            seller__is_active=True,
        )
        .select_related("seller", "variant__page__source")
        .order_by("pk")
    ):
        product_id = offer.variant.product_id
        availability.setdefault(product_id, set()).add(offer.availability)
        offers_by_id[offer.pk] = offer
        if not offer.seller.is_demo:
            url = source_product_url(offer.variant.page)
            if url:
                source_links.setdefault(product_id, {})[url] = {
                    "url": url,
                    "name": offer.seller.name,
                }
    for product in products:
        if not hasattr(product, "min_price"):
            summary = summaries.get(product.pk, {"min_price": None, "store_count": 0})
            product.min_price = summary["min_price"]
            product.price_offer_id = summary.get("offer_id")
            product.store_count = summary["store_count"]
            product.registration_unconfirmed = summary.get("registration_unconfirmed", False)
        product.spec_preview = product_rows(product)[:3]
        offer = offers_by_id.get(getattr(product, "price_offer_id", None))
        product.price_source = offer_source(offer) if offer else None
        product.source_links = [
            link
            for link in source_links.get(product.pk, {}).values()
            if not product.price_source or link["url"] != product.price_source["url"]
        ]
        product.catalog_sellers = sellers.get(product.pk, [])
        product.other_store_count = max(0, len(product.catalog_sellers) - product.store_count)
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


@require_GET
def home(request):
    categories = list(
        Category.objects.annotate(
            product_count=Count(
                "products", filter=Q(products__is_active=True) & live_data("products__")
            )
        ).order_by("order", "pk")
    )
    featured = {}
    for product in sorted(
        search_products(sort="popular"), key=lambda p: (p.is_demo, p.min_price is None)
    ):
        featured.setdefault(product.category_id, product)
    products = decorate(
        [featured[category.pk] for category in categories if category.pk in featured][:10]
    )
    return render(
        request,
        "web/home.html",
        {
            "products": products,
            "categories": categories,
            "product_count": BaseProduct.objects.filter(live_data(), is_active=True).count(),
            "store_count": Store.objects.filter(live_data(), is_active=True).count(),
        },
    )


def search_data(request, category_slug=None):
    params = request.GET.copy()
    if category_slug is not None:
        params["category"] = get_object_or_404(Category, slug=category_slug).slug
    form = SearchForm(params)
    if not form.is_valid():
        return form, [], None
    data = form.cleaned_data.copy()
    query = data.pop("q", "")
    products = search_products(query, **data)
    page = Paginator(products, 12).get_page(request.GET.get("page"))
    decorate(page.object_list)
    return form, products, page


@require_GET
def search(request, category_slug=None):
    form, products, page = search_data(request, category_slug)
    current_category = Category.objects.filter(
        slug=category_slug or request.GET.get("category", "")
    ).first()
    brands = BaseProduct.objects.filter(live_data(), is_active=True)
    if current_category:
        brands = brands.filter(category=current_category)
    technical_names = {"ram_gb", "storage_gb", "screen_inches", "connectivity", "edition"}
    if current_category:
        technical_names &= set(PROFILES.get(current_category.slug, {}).get("identity", []))
    technical_fields = [form[name] for name in form.fields if name in technical_names]
    store_filters = {
        "is_active": True,
        "sources__enabled": True,
        "sources__pages__variants__is_current": True,
    }
    if current_category:
        store_filters["sources__pages__variants__category"] = current_category
    category_stores = Store.objects.filter(live_data(), **store_filters)
    return render(
        request,
        "web/search.html",
        {
            "form": form,
            "page_obj": page,
            "result_count": len(products),
            "current_category": current_category,
            "brands": brands.order_by("brand").values_list("brand", flat=True).distinct(),
            "technical_fields": technical_fields,
            "category_stores": category_stores.distinct().order_by("name"),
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
        BaseProduct.objects.filter(live_data(), pk=pk, is_active=True)
        .select_related("category", "family")
        .first()
    )
    if product is None:
        return render(request, "404.html", status=404)
    form = OfferFilterForm(request.GET)
    valid = form.is_valid()
    filters = form.cleaned_data if valid else {}
    filters = {**filters, "registration": filters.get("registration") or None}
    summary = (
        price_summary(product, **filters)
        if valid
        else {
            "min_price": None,
            "max_price": None,
            "store_count": 0,
            "offer_count": 0,
            "offers": Offer.objects.none(),
        }
    )
    offers = summary["offers"]
    display_summary = summary
    registration_unconfirmed = False
    if (
        valid
        and summary["min_price"] is None
        and requires_registration(product)
        and not filters.get("registration")
    ):
        alternative = price_summary(product, **{**filters, "registration": "any"})
        if alternative["min_price"] is not None:
            display_summary = alternative
            registration_unconfirmed = True
    other_registration_offers = []
    other_registration_stores = []
    if valid and requires_registration(product) and not filters.get("registration"):
        other_registration_offers = eligible_offers(
            product, **{**filters, "registration": "any"}
        ).exclude(registration="registered")
        other_registration_stores = (
            other_registration_offers.order_by("seller__name").values("seller__name").distinct()
        )
    if hasattr(offers, "select_related"):
        offers = offers.select_related("seller", "variant__page__source")
    headline_offer = display_summary["offers"].first() if valid else None
    history = price_history(product, **filters) if valid else []
    if valid:
        record_interaction(request, product, "view")
    colors = (
        Offer.objects.filter(
            live_offers(),
            compatible_authenticity(),
            variant__product=product,
            variant__is_current=True,
        )
        .exclude(color="")
        .values_list("color", flat=True)
        .distinct()
    )
    siblings = BaseProduct.objects.filter(
        live_data(), is_active=True, category=product.category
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
            "specs": product_rows(product),
            "summary": summary,
            "display_summary": display_summary,
            "price_source": offer_source(headline_offer) if headline_offer else None,
            "registration_unconfirmed": registration_unconfirmed,
            "offers": offers,
            "other_registration_offers": other_registration_offers,
            "other_registration_stores": other_registration_stores,
            "offer_form": form,
            "colors": colors,
            "history": history,
            "chart": history_chart(history),
            "anomalies": price_anomalies(product, **filters) if valid else [],
            "related": decorate(list(siblings[:4])),
            "report_form": ReportForm(initial={"product": product.pk}),
        },
        status=200 if valid else 400,
    )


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
                    live_data(), pk__in=ids, is_active=True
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
    if products:
        decorate(products)
        labels = PROFILES.get(products[0].category.slug, {}).get("labels", {})
        keys = list(dict.fromkeys(key for product in products for key in product.attributes))
        rows = [
            {
                "label": labels.get(key, key),
                "values": [product.attributes.get(key, "—") for product in products],
                "different": len({str(product.attributes.get(key, "—")) for product in products})
                > 1,
            }
            for key in keys
        ]
    return render(
        request,
        "web/compare.html",
        {"products": products, "rows": rows, "error": error},
        status=400 if error else 200,
    )


@require_GET
def store_detail(request, slug):
    store = get_object_or_404(Store.objects.filter(live_data()), slug=slug, is_active=True)
    products = (
        BaseProduct.objects.filter(
            live_data(), is_active=True, variants__is_current=True, variants__offers__seller=store
        )
        .select_related("category")
        .distinct()
        .order_by("title")
    )
    page = Paginator(products, 12).get_page(request.GET.get("page"))
    decorate(page.object_list)
    pending_products = (
        SourceVariant.objects.filter(
            page__source__store=store,
            page__source__enabled=True,
            is_current=True,
            product__isnull=True,
            status__in=["review", "unmatched"],
        )
        .values("page_id", "page__title", "page__url")
        .order_by("page__title")
        .distinct()
    )
    return render(
        request,
        "web/store.html",
        {
            "store": store,
            "page_obj": page,
            "report_form": ReportForm(initial={"store": store.pk}),
            "pending_products": pending_products[:12],
            "pending_count": pending_products.count(),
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

    offer = get_object_or_404(
        Offer.objects.filter(live_offers(), compatible_authenticity()).select_related(
            "variant__page__source", "variant__product", "seller"
        ),
        pk=pk,
        variant__is_current=True,
        variant__product__is_active=True,
        seller__is_active=True,
    )
    if offer.seller.is_demo or offer.variant.product.is_demo:
        return redirect("offer", pk=offer.pk)
    url = safe_http_url(offer.variant.page.url)
    if not url:
        raise Http404("نشانی فروشگاه معتبر نیست.")
    try:
        validate_source_url(offer.variant.page.source, url, resolve=False)
    except CrawlError as exc:
        raise Http404("نشانی پیشنهاد با منبع فروشگاه مطابقت ندارد.") from exc
    record_interaction(request, offer.variant.product, "click")
    return HttpResponseRedirect(url)


@require_GET
def offer_detail(request, pk):
    offer = get_object_or_404(
        Offer.objects.filter(live_offers(), compatible_authenticity()).select_related(
            "seller", "variant__page", "variant__product__category"
        ),
        pk=pk,
        variant__is_current=True,
        variant__product__is_active=True,
        seller__is_active=True,
    )
    return render(
        request,
        "web/offer.html",
        {
            "offer": offer,
            "product": offer.variant.product,
            "specs": product_rows(offer.variant.product),
        },
    )


@require_GET
@staff_required
def operations(request):
    reviews = (
        ReviewTask.objects.filter(status="pending")
        .select_related("variant__category", "variant__page__source__store", "suggested_product")
        .order_by("created_at")
    )
    review_page = Paginator(reviews, 8).get_page(request.GET.get("page"))
    for task in review_page.object_list:
        task.candidates = BaseProduct.objects.filter(
            category_id=task.variant.category_id, is_active=True
        ).order_by("title")[:100]
    products = BaseProduct.objects.filter(is_active=True).order_by("title")
    stats = {
        "products": products.count(),
        "variants": SourceVariant.objects.filter(is_current=True).count(),
        "reviews": reviews.count(),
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
            "reports": Report.objects.filter(status="new")
            .select_related("product", "store")
            .order_by("created_at")[:30],
            "runs": CrawlRun.objects.select_related("source__store").order_by("-started_at")[:10],
            "discovery_runs": MerchantDiscoveryRun.objects.order_by("-pk")[:5],
            "decisions": MatchDecision.objects.select_related(
                "variant", "product", "actor"
            ).order_by("-created_at")[:15],
            "model_runs": ModelRun.objects.order_by("-created_at")[:3],
            "all_products": products[:300],
            "category_stats": Category.objects.annotate(product_count=Count("products")),
            "crawl_health": crawl_health(),
        },
    )


@require_POST
@staff_required
def review_action(request, pk):
    from matching.services import approve_match, create_product_from_variant, reject_match

    action = request.POST.get("action")
    if action not in {"approve", "reject", "create"}:
        return render(
            request, "web/action_error.html", {"error": "عملیات بررسی معتبر نیست."}, status=400
        )
    try:
        with transaction.atomic():
            task = get_object_or_404(
                ReviewTask.objects.select_for_update().select_related("variant"), pk=pk
            )
            if task.status != "pending" or not task.variant.is_current:
                raise ValueError("این مورد قبلاً رسیدگی شده یا نسخهٔ آن قدیمی است.")
            reason = request.POST.get("reason", "").strip()[:2000]
            if action == "create":
                product = create_product_from_variant(task.variant, actor=request.user)
                task.variant.refresh_from_db()
                if task.variant.product_id != product.pk:
                    approve_match(task.variant, product, actor=request.user, reason=reason)
            else:
                product_id = request.POST.get("product", "").strip()
                if not product_id:
                    raise ValueError("برای تأیید یا رد، محصول پایه را انتخاب کنید.")
                product = get_object_or_404(
                    BaseProduct,
                    pk=product_id,
                    is_active=True,
                )
                if action == "approve":
                    approve_match(task.variant, product, actor=request.user, reason=reason)
                else:
                    reject_match(task.variant, product, actor=request.user, reason=reason)
            task.refresh_from_db()
            if task.status == "pending":
                task.status = "approved" if action != "reject" else "rejected"
                task.resolved_at = timezone.now()
                task.save(update_fields=["status", "resolved_at"])
        messages.success(request, "تصمیم بررسی ثبت شد.")
    except (ValidationError, ValueError, TypeError) as exc:
        messages.error(request, "ثبت تصمیم انجام نشد: " + str(exc))
    return redirect("operations")


@require_POST
@staff_required
def undo_match(request, pk):
    from matching.services import undo_decision

    decision = get_object_or_404(MatchDecision, pk=pk)
    try:
        undo_decision(decision, actor=request.user)
        messages.success(request, "تصمیم بازگردانده شد؛ سوابق آن حفظ شده است.")
    except (ValidationError, ValueError) as exc:
        messages.error(request, "بازگردانی انجام نشد: " + str(exc))
    return redirect("operations")


@require_POST
@staff_required
def merge(request):
    from matching.services import merge_products

    try:
        source = get_object_or_404(BaseProduct, pk=request.POST.get("source"), is_active=True)
        target = get_object_or_404(BaseProduct, pk=request.POST.get("target"), is_active=True)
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
    decorate([product])
    return {
        "id": product.pk,
        "title": product.title,
        "brand": product.brand,
        "model": product.model,
        "category": product.category.slug,
        "min_price": product.min_price,
        "registration_unconfirmed": getattr(product, "registration_unconfirmed", False),
        "store_count": product.store_count,
        "is_demo": product.is_demo,
        "image_url": safe_http_url(product.image_url),
        "url": reverse("product", args=[product.pk]),
    }


@require_GET
def api_search(request):
    form, products, page = search_data(request)
    if page is None:
        return JsonResponse(
            {"error": "invalid_filters", "details": form.errors.get_json_data()}, status=400
        )
    return JsonResponse(
        {
            "count": len(products),
            "page": page.number,
            "pages": page.paginator.num_pages,
            "results": [serialize_product(product) for product in page],
        },
        json_dumps_params={"ensure_ascii": False},
    )


@require_GET
def api_product(request, pk):
    product = (
        BaseProduct.objects.select_related("category")
        .filter(live_data(), pk=pk, is_active=True)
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
    summary = price_summary(product, **filters)
    data = serialize_product(product)
    data["min_price"] = summary["min_price"]
    data["registration_unconfirmed"] = False
    data["store_count"] = summary["store_count"]
    data["attributes"] = product.attributes
    data["description"] = product.description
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
            "condition": offer.condition,
            "registration": offer.registration,
            "last_seen_at": offer.last_seen_at.isoformat(),
            "is_demo": offer.seller.is_demo or product.is_demo,
        }
        for offer in summary["offers"].select_related("seller")
    ]
    return JsonResponse(data, json_dumps_params={"ensure_ascii": False})


@require_GET
def api_history(request, pk):
    product = BaseProduct.objects.filter(live_data(), pk=pk, is_active=True).first()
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
            "history": price_history(product, **filters),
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
