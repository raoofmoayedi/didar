"""Export observed live-catalog coverage, without confusing it with all-store coverage."""

import json
import os
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.db.models import Count  # noqa: E402
from django.utils import timezone  # noqa: E402

from catalog.models import (  # noqa: E402
    CatalogProduct,
    Category,
    CrawlRun,
    MatchDecision,
    Offer,
    RetailerProductPage,
    RetailerVariant,
    ReviewTask,
    Source,
)
from catalog.services.pricing import price_summaries  # noqa: E402
from web.url_safety import safe_http_url  # noqa: E402


def report():
    products = list(
        CatalogProduct.objects.filter(is_demo=False, is_active=True).select_related("category")
    )
    variants = RetailerVariant.objects.filter(page__source__store__is_demo=False, is_current=True)
    prices = price_summaries(products, registration="any")
    sources = []
    for source in Source.objects.filter(store__is_demo=False).order_by("key"):
        run = CrawlRun.objects.filter(source=source).order_by("-pk").first()
        sources.append(
            {
                "key": source.key,
                "configured_urls": len(source.config.get("urls", [])),
                "pages_stored": RetailerProductPage.objects.filter(source=source).count(),
                "run_id": run.pk if run else None,
                "status": run.status if run else None,
                "processed": run.processed if run else 0,
                "failed": run.failed if run else 0,
                "errors": run.errors if run else [],
                "coverage": run.coverage if run else {},
            }
        )
    shared = list(
        variants.exclude(product=None)
        .values("product_id", "product__model")
        .annotate(store_count=Count("page__source__store_id", distinct=True))
        .filter(store_count__gte=2)
    )
    return {
        "observed_at": timezone.now().isoformat(),
        "entire_store_catalog_verified": False,
        "live_products": len(products),
        "live_products_with_images": sum(bool(safe_http_url(p.image_url)) for p in products),
        "live_pages": RetailerProductPage.objects.filter(source__store__is_demo=False).count(),
        "live_current_variants": variants.count(),
        "live_matched_variants": variants.exclude(product=None).count(),
        "live_offers": Offer.objects.filter(variant__in=variants).count(),
        "products_with_current_cash_price_any_registration": len(prices),
        "products_with_two_priced_stores_any_registration": sum(
            v["site_count"] >= 2 for v in prices.values()
        ),
        "cross_store_identities": shared,
        "pending_review_reasons": dict(
            Counter(
                ReviewTask.objects.filter(variant__in=variants, status="pending").values_list(
                    "reason", flat=True
                )
            )
        ),
        "matching_methods": list(
            MatchDecision.objects.filter(variant__in=variants)
            .values("method", "decision")
            .annotate(count=Count("pk"))
        ),
        "categories": [
            {
                "slug": category.slug,
                "products": sum(p.category_id == category.pk for p in products),
                "pages": variants.filter(category=category).values("page_id").distinct().count(),
                "priced_products": sum(
                    p.pk in prices for p in products if p.category_id == category.pk
                ),
            }
            for category in Category.objects.all()
        ],
        "sources": sources,
    }


if __name__ == "__main__":
    data = report()
    output = ROOT / "data" / "live-report.json"
    output.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        json.dumps({k: v for k, v in data.items() if k != "sources"}, ensure_ascii=False, indent=2)
    )
