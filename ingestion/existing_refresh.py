"""Bounded round-robin refresh of already recorded retailer product pages."""

from copy import copy

from django.conf import settings

from catalog.models import Category, CrawlRun
from catalog.services.visibility import catalog_categories


def refresh_wire_limit(config):
    """Bound transferred bytes separately from the decompressed HTML parser limit."""
    try:
        maximum = int(config.get("max_response_bytes", 2 * 1024 * 1024))
    except (TypeError, ValueError):
        maximum = 10 * 1024 * 1024
    return max(1024, min(maximum, 1024 * 1024))


def failed_refresh_delay(source, run_id):
    """Reduce repeated unsuccessful downloads; never penalize a partial success."""
    interval = max(source.interval_minutes, 1)
    failures = 1
    for status in (
        CrawlRun.objects.filter(source=source, coverage__scope="existing_pages_refresh", pk__lt=run_id)
        .exclude(status="running")
        .order_by("-pk")
        .values_list("status", flat=True)[:4]
    ):
        if status != "failed":
            break
        failures += 1
    return max(interval, min(1440, interval * 2 ** failures))


def existing_refresh_scope(source):
    previous = (
        CrawlRun.objects.filter(source=source, coverage__scope="existing_pages_refresh")
        .exclude(status="running")
        .order_by("-pk")
        .first()
    )
    cursor = (previous.coverage.get("refresh_cursor") or 0) if previous else 0
    if not isinstance(cursor, int):
        cursor = 0
    pages = source.pages.filter(
        variants__is_current=True,
        variants__category__in=Category.objects.filter(catalog_categories()),
    )
    pages = pages.order_by("pk").values_list("pk", "external_id", "url").distinct()
    limit = settings.CRAWL_EXISTING_BATCH_SIZE
    selected = list(pages.filter(pk__gt=cursor)[:limit])
    if len(selected) < limit:
        selected += list(pages.filter(pk__lte=cursor)[: limit - len(selected)])
    configured = {
        entry["url"]: entry
        for entry in source.config.get("urls", [])
        if isinstance(entry, dict) and "url" in entry
    }
    scoped = copy(source)
    scoped.config = {
        **source.config,
        "urls": [configured.get(url, url) for _, _, url in selected],
        "cache_images": False,
        "respect_robots": True,
        "retries": 0,
        "max_wire_bytes": refresh_wire_limit(source.config),
    }
    scoped.config.pop("discovery", None)
    return (
        scoped,
        {external_id for _, external_id, _ in selected},
        {
            "scope": "existing_pages_refresh",
            "refresh_cursor": selected[-1][0] if selected else cursor,
            "selected_existing_pages": len(selected),
            "bounded_refresh": True,
        },
    )
