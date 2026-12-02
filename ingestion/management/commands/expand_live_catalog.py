"""Expand built-in retailer sources using their published, category-scoped sitemaps."""

import json
from math import ceil

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from catalog.models import Category, CrawlRun, Source, Store
from ingestion.management.commands.configure_live import CATALOGS, category_discovery
from ingestion.tasks import DEFAULT_CRAWL_SOFT_LIMIT, MAX_CRAWL_SOFT_LIMIT

FARNAA_PRODUCT_SITEMAP = "https://farnaa.com/product-sitemap.xml"
TECHNOLIFE_LISTING_SITEMAPS = (
    "https://www.technolife.com/sitemap-plp-category-1.xml.gz",
    "https://www.technolife.com/sitemap-plp-category-brand-1.xml.gz",
    "https://www.technolife.com/sitemap-plp-facet-1.xml.gz",
)


def expanded_category_discovery(adapter, category):
    if adapter == "farnaa" and category == "network":
        return {
            "sitemaps": [{"url": FARNAA_PRODUCT_SITEMAP, "category": category}],
            "product_url_patterns": ["/product/[0-9]*/modem/*"],
            "max_pages": 10,
            "max_products": 5000,
            "bounded_refresh": True,
            "skip_disallowed_pagination": True,
        }
    discovery = category_discovery(adapter, category, max_pages=10, max_products=5000)
    if adapter == "farnaa":
        discovery["sitemaps"] = [{"url": FARNAA_PRODUCT_SITEMAP, "category": category}]
    else:
        path = CATALOGS[adapter]["categories"][category]
        discovery.update(
            catalog_sitemaps=[
                {"url": url, "category": category} for url in TECHNOLIFE_LISTING_SITEMAPS
            ],
            catalog_url_patterns=[path, path + "/", path + "/*"],
            # The retailer explicitly disallows query-string pagination. Its
            # published category/brand/facet pages have their own canonical URLs.
            product_selector='article > section a[href^="/product-"]:not([href*="?"]):has(h2)',
            next_selector="",
            queryless=True,
            max_pages=1000,
        )
    return discovery


def expanded_crawl_time_limit(source):
    """Allow the measured full run to finish, with bounded headroom for growth."""
    last = (
        source.runs.filter(
            status__in=("success", "partial"),
            finished_at__isnull=False,
            coverage__max_products=5000,
        )
        .order_by("-pk")
        .first()
    )
    if last is None:
        return MAX_CRAWL_SOFT_LIMIT
    seconds = (last.finished_at - last.started_at).total_seconds()
    return max(DEFAULT_CRAWL_SOFT_LIMIT, min(MAX_CRAWL_SOFT_LIMIT, ceil(seconds * 1.5 + 300)))


class Command(BaseCommand):
    help = "Expand configured live retailer categories from published product and listing sitemaps."

    def add_arguments(self, parser):
        parser.add_argument("--store", choices=list(CATALOGS))
        parser.add_argument("--category")

    @transaction.atomic
    def handle(self, *args, **options):
        expanded = 0
        for adapter, definition in CATALOGS.items():
            if options["store"] and options["store"] != adapter:
                continue
            store = Store.objects.filter(slug=adapter, is_demo=False, is_active=True).first()
            if store is None:
                continue
            categories = list(definition["categories"])
            if adapter == "farnaa":
                categories.append("network")
            for category in categories:
                if category == "camera" and not settings.CATALOG_CAMERA_ENABLED:
                    continue
                if options["category"] and options["category"] != category:
                    continue
                key = f"live-{adapter}-{category}"
                source = Source.objects.select_for_update().filter(key=key).first()
                if source is None:
                    if (
                        adapter != "farnaa"
                        or category != "network"
                        or not Category.objects.filter(slug=category).exists()
                    ):
                        continue
                    source = Source.objects.create(
                        store=store,
                        key=key,
                        adapter=adapter,
                        base_url=definition["origin"],
                        config={
                            "urls": [],
                            "defaults": {"category": category},
                            "cache_images": True,
                            "allow_structured_identity": False,
                            "max_response_bytes": 10485760,
                            "timeout_seconds": 20,
                            "retries": 1,
                        },
                    )
                if (
                    source.store_id != store.pk
                    or source.adapter != adapter
                    or source.base_url != definition["origin"]
                    or source.config.get("defaults", {}).get("category") != category
                ):
                    raise CommandError(f"Source identity conflicts with built-in scope: {key}")
                if (
                    source.crawl_lease_expires_at and source.crawl_lease_expires_at > timezone.now()
                ) or CrawlRun.objects.filter(
                    source=source, status="running", finished_at__isnull=True
                ).exists():
                    raise CommandError(f"Source has an active crawl: {key}")
                source.config = {
                    **source.config,
                    "discovery": expanded_category_discovery(adapter, category),
                    "crawl_time_limit_seconds": expanded_crawl_time_limit(source),
                    "selection": {
                        **source.config.get("selection", {}),
                        "expanded_from_sitemaps": True,
                        "catalog_exhaustive": False,
                        "selected_at": timezone.now().isoformat(),
                    },
                }
                source.save(update_fields=["config"])
                expanded += 1
                self.stdout.write(json.dumps({"source": key, "expanded_from_sitemaps": True}))
        if not expanded:
            raise CommandError("Configure live sources before expanding their catalog scope")
