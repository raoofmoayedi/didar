"""Read-only data-pipeline health; deliberately separate from web liveness."""

from datetime import timedelta

from django.conf import settings
from django.db.models import Count, Max, Min, OuterRef, Q, Subquery
from django.utils import timezone

from catalog.models import CrawlRun, Offer, Source
from catalog.services.visibility import compatible_authenticity, live_data, live_offers

SCHEDULER_GRACE_MINUTES = 10  # The scheduler normally checks every five minutes.
ISSUE_LABELS = {
    "no_sources": "هیچ منبع فعالی برای پایش وجود ندارد.",
    "overdue": "زمان دریافت بعدی گذشته است؛ زمان‌بند و کارگر را بررسی کنید.",
    "expired_lease": "مهلت اجرای خزش گذشته و هنوز آزاد نشده است.",
    "unfinished_run": "خزش قبلی بدون پایان ثبت‌شده رها شده است.",
    "crawl_failed": "آخرین دریافت ناموفق یا همراه با خطا بوده است.",
    "incomplete_scope": "آخرین دریافت محدودهٔ تنظیم‌شده را کامل نکرده است.",
    "crawl_stale": "دریافت تازه در فاصلهٔ زمان‌بندی‌شده ثبت نشده است.",
    "stale_prices": "بخشی از قیمت‌های موجود به دلیل گذشت زمان قابل نمایش نیستند.",
    "future_prices": "زمان ثبت برخی قیمت‌ها جلوتر از زمان فعلی است.",
    "volume_drop": "تعداد رکوردهای دریافت‌شده کمتر از نصف دریافت موفق قبلی است.",
}


def crawl_health(*, now=None):
    """Return actionable signals without network requests, mutations or credentials.

    A source with a valid lease is allowed to work beyond its due time. Stale
    offers still raise an alert during that work. Out-of-stock products are not
    counted as missing/stale prices. Counts are offers, not unique products.
    """
    now = now or timezone.now()
    grace = timedelta(minutes=SCHEDULER_GRACE_MINUTES)
    cutoff = now - timedelta(hours=settings.PRICE_MAX_AGE_HOURS)
    future = now + timedelta(minutes=5)
    runs = CrawlRun.objects.filter(source_id=OuterRef("pk")).order_by("-started_at", "-pk")
    sources = list(
        Source.objects.filter(live_data("store__"), enabled=True, store__is_active=True)
        .select_related("store")
        .annotate(
            latest_run_id=Subquery(runs.values("pk")[:1]),
            completed_run_id=Subquery(runs.exclude(status="running").values("pk")[:1]),
        )
        .order_by("store__name", "key")
    )
    latest_runs = CrawlRun.objects.in_bulk(
        {pk for s in sources for pk in (s.latest_run_id, s.completed_run_id) if pk}
    )
    offer_stats = {
        row.pop("variant__page__source_id"): row
        for row in Offer.objects.filter(
            # Internal pipeline monitoring must see raw price observations even
            # when a public merchandising rule hides a product.
            live_offers(apply_price_floor=False),
            compatible_authenticity(),
            variant__page__source_id__in=[s.pk for s in sources],
            variant__product__is_active=True,
            variant__is_current=True,
            seller__is_active=True,
            availability="in_stock",
            condition="new",
            price_kind="cash",
            price_toman__gt=0,
        )
        .order_by()
        .values("variant__page__source_id")
        .annotate(
            current=Count("pk", filter=Q(last_seen_at__gte=cutoff, last_seen_at__lte=future)),
            stale=Count("pk", filter=Q(last_seen_at__lt=cutoff)),
            future=Count("pk", filter=Q(last_seen_at__gt=future)),
            oldest=Min("last_seen_at"),
            newest=Max("last_seen_at"),
        )
    }
    rows = []
    for source in sources:
        latest = latest_runs.get(source.latest_run_id)
        completed = latest_runs.get(source.completed_run_id)
        active_lease = bool(
            source.crawl_lease_token
            and source.crawl_lease_expires_at
            and source.crawl_lease_expires_at > now
        )
        codes = []
        if source.crawl_lease_token and not active_lease:
            codes.append("expired_lease")
        if not active_lease and source.next_crawl_at < now - grace:
            codes.append("overdue")
        if latest and latest.status == "running":
            if not active_lease and latest.started_at < now - grace:
                codes.append("unfinished_run")
        # Starting a retry must not clear the last completed failure.
        if completed:
            if completed.status != "success" or completed.failed:
                codes.append("crawl_failed")
            if completed.coverage.get("complete_within_configured_scope") is False:
                codes.append("incomplete_scope")
            if (
                not active_lease
                and completed.finished_at
                and completed.finished_at
                < now - timedelta(minutes=max(source.interval_minutes, 1)) - grace
            ):
                codes.append("crawl_stale")
            previous = (
                CrawlRun.objects.filter(
                    source=source, status="success", started_at__lt=completed.started_at
                )
                .order_by("-started_at", "-pk")
                .first()
            )
            if (
                previous
                and previous.processed >= 5
                and completed.processed * 2 < previous.processed
            ):
                codes.append("volume_drop")
        counts = offer_stats.get(
            source.pk, {"current": 0, "stale": 0, "future": 0, "oldest": None, "newest": None}
        )
        if counts["stale"]:
            codes.append("stale_prices")
        if counts["future"]:
            codes.append("future_prices")
        rows.append(
            {
                "source_id": source.pk,
                "source": source.key,
                "store": source.store.name,
                "status": "warning" if codes else "ok",
                "running": active_lease,
                "next_crawl_at": source.next_crawl_at,
                "last_run_at": latest.started_at if latest else None,
                "last_run_status": latest.status if latest else "not_started",
                "prices": counts,
                "issues": [{"code": code, "message": ISSUE_LABELS[code]} for code in codes],
            }
        )
    global_issues = (
        [] if sources else [{"code": "no_sources", "message": ISSUE_LABELS["no_sources"]}]
    )
    alert_count = len(global_issues) + sum(len(row["issues"]) for row in rows)
    return {
        "status": "warning" if alert_count else "ok",
        "checked_at": now,
        "price_max_age_hours": settings.PRICE_MAX_AGE_HOURS,
        "scheduler_grace_minutes": SCHEDULER_GRACE_MINUTES,
        "alert_count": alert_count,
        "issues": global_issues,
        "sources": rows,
    }
