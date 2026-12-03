"""Generate smaller images from existing files, with no retailer requests."""
import json
from collections import Counter

from django.core.management.base import BaseCommand

from catalog.models import CatalogProduct
from catalog.services.observed_pricing import public_observed_offers
from catalog.services.visibility import public_catalog_products, public_visibility_scope
from ingestion.product_images import cached_image_file
from ingestion.product_thumbnails import build_thumbnail, cached_thumbnail_file


class Command(BaseCommand):
    help = "Build WebP derivatives from locally cached public catalog photos only."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, help="Maximum distinct local files to process")

    def handle(self, *args, **options):
        with public_visibility_scope():
            urls = set(
                CatalogProduct.objects.filter(public_catalog_products(), is_active=True)
                .exclude(image_url="")
                .order_by()
                .values_list("image_url", flat=True)
            )
            urls.update(
                public_observed_offers()
                .exclude(variant__image_url="")
                .order_by()
                .values_list("variant__image_url", flat=True)
                .distinct()
            )
        counts = Counter()
        before = after = 0
        limit = options["limit"]
        for url in sorted(urls):
            original = cached_image_file(url)
            if original is None:
                counts["remote_only"] += 1
                continue
            if limit is not None and counts["processed"] >= max(0, limit):
                break
            counts["processed"] += 1
            status = build_thumbnail(original)
            counts[status] += 1
            thumb = cached_thumbnail_file(original)
            if thumb:
                before += original.stat().st_size
                after += thumb[1].stat().st_size
        report = {
            "catalog_image_urls": len(urls),
            **dict(counts),
            "original_bytes": before,
            "thumbnail_bytes": after,
        }
        self.stdout.write(json.dumps(report))
