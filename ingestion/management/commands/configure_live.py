"""Discover a reviewable initial catalog from public retailer category pages."""

import json
import re
from urllib.parse import urldefrag, urljoin, urlsplit

from bs4 import BeautifulSoup
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from catalog.models import Category, Source, Store
from ingestion.discovery import RobotsPolicy
from ingestion.http import CrawlError, SafeHTTPClient, validate_source_url

CATALOGS = {
    "technolife": {
        "name": "تکنولایف",
        "origin": "https://www.technolife.com",
        "categories": {
            "phone": "/category/mobile/mobile-phone",
            "television": "/category/multimedia/television",
            "laptop": "/category/laptop-equipment/laptop",
            "tablet": "/category/tablet-equipment/tablet",
            "monitor": "/category/pc-equipment/monitor",
            "audio": "/category/audio-devices/earphones",
            "watch": "/category/wearable-gadget/smartwatch",
            "console": "/category/gaming/gaming-consoles",
            "camera": "/category/multimedia/camera/photo-camera",
            "network": "/category/networking/modem/access-point-router",
        },
    },
    "farnaa": {
        "name": "فرنا",
        "origin": "https://farnaa.com",
        "categories": {
            "phone": "/category/mobile",
            "laptop": "/category/laptop",
            "tablet": "/category/tablet",
            "television": "/category/video-and-audio/television",
            "audio": "/category/headphones-headsets-and-hands-free/handsfree",
            "watch": "/category/smart-watch-and-bracelet/smart-watch",
            "console": "/category/game-console/console",
        },
    },
}
COMMON_PRODUCT = {
    "technolife": "https://www.technolife.com/product-99485/",
    "farnaa": "https://farnaa.com/product/43540/mobile/samsung-galaxy-a56-5g-256gb-and-8gb-ram-mobile-phone",
}
FARNAA_SEGMENTS = {
    "phone": {"mobile"},
    "laptop": {"laptop"},
    "tablet": {"tablet"},
    "television": {"television"},
    "audio": {
        "handsfree",
        "headphone",
        "headset",
        "headphones-and-headsets",
        "headphones-headsets-and-hands-free",
    },
    "watch": {"smart-watch", "smartwatch", "smart-watch-and-bracelet"},
    "console": {"console", "game-console"},
}


def category_discovery(adapter, category, *, max_pages=3, max_products=90):
    """Refresh only retailer listing cards and observed category pagination.

    No store-wide sitemap or guessed page URLs are used. The result remains a
    bounded category sample, including when the retailer exposes no next link.
    """
    definition = CATALOGS[adapter]
    path = definition["categories"][category]
    if adapter == "technolife":
        # Product paths do not encode category: restrict selection to the
        # category's actual grid title links, excluding navigation and promos.
        selector = 'article > section a[href^="/product-"]:has(h2)'
        # Canonical seeds first redirect from /product-ID/ to /product-ID
        # before the retailer serves its title slug. Both shapes are in scope.
        products = ["/product-[0-9]*"]
    else:
        selector = (
            '.item-product .title-box a[href^="/product/"], '
            'article.plp-card .plp-card__title a[href^="/product/"]'
        )
        products = [f"/product/[0-9]*/{segment}/*" for segment in sorted(FARNAA_SEGMENTS[category])]
    return {
        "catalogs": [{"url": definition["origin"] + path, "category": category}],
        "product_selector": selector,
        "product_url_patterns": products,
        "catalog_url_patterns": [path, path + "/"],
        # Only actual pagination anchors with this exact category path. The
        # runtime category patterns also constrain redirects before fetching.
        "next_selector": f'a[href^="{path}?page="], a[href^="{path}/?page="]',
        "skip_disallowed_pagination": True,
        "bounded_refresh": True,
        "max_pages": max_pages,
        "max_products": max_products,
    }


def _retain_seed_urls(existing, chosen):
    """Preserve per-URL metadata and prior seeds when enabling refresh."""
    urls = {}
    for entry in [*existing, *chosen]:
        url = entry if isinstance(entry, str) else entry["url"]
        urls.setdefault(url, entry)
    if len(urls) > 500:
        raise CrawlError("Retained and selected seed URLs exceed the 500 URL limit")
    return list(urls.values())


class Command(BaseCommand):
    help = "Configure live retailer sources from bounded, robots-aware category discovery."

    def add_arguments(self, parser):
        parser.add_argument("--store", choices=list(CATALOGS))
        parser.add_argument("--category")
        parser.add_argument("--per-category", type=int, default=30)
        parser.add_argument(
            "--refresh-catalog",
            action="store_true",
            help="Opt in to bounded category rediscovery during every scheduled crawl",
        )
        parser.add_argument("--catalog-pages", type=int, default=3)
        parser.add_argument("--catalog-products", type=int, default=90)
        parser.add_argument(
            "--auto-catalog",
            action="store_true",
            help="Enable exact structured identity cataloging; uncertain identities still require review",
        )

    def handle(self, *args, **options):
        cap = options["per_category"]
        if not 1 <= cap <= 500:
            raise CommandError("per-category must be between 1 and 500")
        if not 1 <= options["catalog_pages"] <= 10:
            raise CommandError("catalog-pages must be between 1 and 10")
        if not 1 <= options["catalog_products"] <= 500:
            raise CommandError("catalog-products must be between 1 and 500")
        if options["refresh_catalog"] and options["catalog_products"] < cap:
            raise CommandError("catalog-products must be at least per-category")
        allowed = {
            category
            for adapter, definition in CATALOGS.items()
            if not options["store"] or options["store"] == adapter
            for category in definition["categories"]
            if category != "camera" or settings.CATALOG_CAMERA_ENABLED
        }
        if options["category"] and options["category"] not in allowed:
            raise CommandError("Unknown or unsupported category for the selected retailer")
        errors = []
        for adapter, definition in CATALOGS.items():
            if options["store"] and options["store"] != adapter:
                continue
            store, _ = Store.objects.get_or_create(
                slug=adapter,
                defaults={
                    "name": definition["name"],
                    "website": definition["origin"],
                    "is_demo": False,
                },
            )
            if store.is_demo:
                raise CommandError("A live merchant must not use a demo store")
            probe = Source(
                store=store,
                base_url=definition["origin"],
                config={"max_response_bytes": 10485760, "retries": 1, "timeout_seconds": 20},
            )
            client = SafeHTTPClient(probe)
            try:
                policy = RobotsPolicy(
                    client.get(definition["origin"] + "/robots.txt", content_types=("text/plain",))
                )
            except CrawlError as error:
                errors.append(f"{adapter}: {error}")
                continue

            def guard(url):
                if not policy.allows(url):
                    raise CrawlError("robots.txt disallows this catalog URL")

            for category, path in definition["categories"].items():
                if category == "camera" and not settings.CATALOG_CAMERA_ENABLED:
                    continue
                if options["category"] and category != options["category"]:
                    continue
                if not Category.objects.filter(slug=category).exists():
                    raise CommandError("Initialize category contracts before live discovery")
                url = definition["origin"] + path
                try:
                    html = client.get(url, url_guard=guard)
                    soup = BeautifulSoup(html, "html.parser")
                    urls = {}
                    if category == "phone":
                        urls[COMMON_PRODUCT[adapter]] = None
                    seen_product_ids = set()
                    if category == "phone":
                        seen_product_ids.add("99485" if adapter == "technolife" else "43540")
                    anchors = soup.select("a[href]")
                    if options["refresh_catalog"]:
                        anchors = soup.select(
                            category_discovery(adapter, category)["product_selector"]
                        )
                    elif adapter == "farnaa":
                        anchors = soup.select(".item-product a[href]") + anchors
                    for anchor in anchors:
                        target = urldefrag(urljoin(client.last_url or url, anchor["href"]))[0]
                        parts = urlsplit(target)
                        if parts.hostname != urlsplit(definition["origin"]).hostname:
                            continue
                        pattern = (
                            r"/product-(\d+)(?:/|$)"
                            if adapter == "technolife"
                            else r"/product/(\d+)/"
                        )
                        if not re.match(pattern, parts.path):
                            continue
                        product_id = re.match(pattern, parts.path)[1]
                        if product_id in seen_product_ids:
                            continue
                        validate_source_url(probe, target, resolve=False)
                        if not policy.allows(target):
                            continue
                        if adapter == "farnaa":
                            segment = parts.path.split("/")[3].lower()
                            allowed = FARNAA_SEGMENTS[category]
                            if segment not in allowed:
                                continue
                        if adapter == "technolife":
                            target = definition["origin"] + re.match(pattern, parts.path)[0]
                        urls[target] = None
                        seen_product_ids.add(product_id)
                    if not urls:
                        raise CrawlError("No product URLs found for this category")
                    chosen = list(urls)[:cap]
                    config = {
                        "urls": chosen,
                        "defaults": {"category": category},
                        "max_response_bytes": 10485760,
                        "timeout_seconds": 20,
                        "retries": 1,
                        "cache_images": True,
                        "allow_structured_identity": options["auto_catalog"],
                        "selection": {
                            "catalog_url": url,
                            "observed_links": len(urls),
                            "selected_links": len(chosen),
                            "catalog_exhaustive": False,
                            "selected_at": timezone.now().isoformat(),
                        },
                    }
                    if adapter == "technolife" and category == "phone":
                        config["defaults"]["registration"] = "registered"
                        config["registration_evidence"] = (
                            definition["origin"] + "/staticpage/page-10/"
                        )
                    if options["refresh_catalog"]:
                        config["discovery"] = category_discovery(
                            adapter,
                            category,
                            max_pages=options["catalog_pages"],
                            max_products=options["catalog_products"],
                        )
                    with transaction.atomic():
                        source, created = Source.objects.select_for_update().get_or_create(
                            key=f"live-{adapter}-{category}",
                            defaults={
                                "store": store,
                                "base_url": definition["origin"],
                                "adapter": adapter,
                                "config": config,
                                "interval_minutes": 360,
                            },
                        )
                        if not created:
                            if (
                                source.store_id != store.pk
                                or source.adapter != adapter
                                or source.base_url != definition["origin"]
                            ):
                                raise CrawlError(
                                    "Existing source identity conflicts with live adapter"
                                )
                            if (
                                source.crawl_lease_expires_at
                                and source.crawl_lease_expires_at > timezone.now()
                            ):
                                raise CrawlError(
                                    "Source has an active crawl; configuration retained"
                                )
                            if options["refresh_catalog"] or "discovery" in source.config:
                                seeds = _retain_seed_urls(source.config.get("urls", []), chosen)
                                config = {**source.config, **config, "urls": seeds}
                                config["defaults"] = {
                                    **source.config.get("defaults", {}),
                                    **config["defaults"],
                                }
                                if len(seeds) > config["discovery"]["max_products"]:
                                    raise CrawlError(
                                        "catalog-products must cover all retained seed URLs"
                                    )
                                config["allow_structured_identity"] = (
                                    source.config.get("allow_structured_identity", False)
                                    or options["auto_catalog"]
                                )
                            source.config = config
                            source.save(update_fields=["config"])
                    self.stdout.write(
                        json.dumps(
                            {
                                "source": source.key,
                                "selected": len(chosen),
                                "observed_links": len(urls),
                                "exhaustive": False,
                                "recurring_category_discovery": "discovery" in source.config,
                            },
                            ensure_ascii=True,
                        )
                    )
                except Exception as error:
                    errors.append(f"{adapter}/{category}: {error}")
        if errors:
            raise CommandError("; ".join(errors))
