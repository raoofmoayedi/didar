import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from catalog.demo import CATALOG, STORES, demo_record
from catalog.models import (
    CatalogProduct,
    Category,
    InteractionEvent,
    Report,
    RetailerVariant,
    Source,
    Store,
)
from catalog.profiles import PROFILES, identity_key
from catalog.services.visibility import catalog_categories
from ingestion.services import ingest_record
from matching.services import create_product_from_variant, match_variant


class Command(BaseCommand):
    help = "Seed 10 fictional categories, 20 products, 3 stores, seven days of history and review cases."

    def add_arguments(self, parser):
        parser.add_argument(
            "--demo-user",
            action="store_true",
            help="DEBUG only: create demo_operator and save a generated local password",
        )

    @transaction.atomic
    def handle(self, *args, **options):
        if not settings.CATALOG_DEMO_ENABLED:
            raise CommandError(
                "Demo seeding requires DJANGO_DEBUG=1 and CATALOG_DEMO_ENABLED=1. Use an isolated demo database."
            )
        if options["demo_user"] and not settings.DEBUG:
            raise CommandError("Demo operator is allowed only with DJANGO_DEBUG=1")
        for order, (slug, profile) in enumerate(PROFILES.items()):
            Category.objects.update_or_create(
                slug=slug,
                defaults={
                    "name": profile["name"],
                    "icon": profile["icon"],
                    "order": order,
                    "schema_version": profile["version"],
                },
            )
        visible_categories = set(
            Category.objects.filter(catalog_categories()).values_list("slug", flat=True)
        )
        today = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
        sources = []
        for store_index, (slug, name) in enumerate(STORES):
            store, _ = Store.objects.get_or_create(
                slug=f"demo-{slug}",
                defaults={"name": name, "website": f"https://{slug}.example", "is_demo": True},
            )
            if not store.is_demo:
                raise CommandError(f"Refusing to overwrite non-demo store: {store.slug}")
            source, _ = Source.objects.get_or_create(
                key=f"demo-{slug}",
                defaults={
                    "store": store,
                    "adapter": "inline",
                    "base_url": store.website,
                    "interval_minutes": 60,
                },
            )
            if source.store_id != store.pk or source.adapter != "inline":
                raise CommandError(f"Demo source configuration was changed: {source.key}")
            latest_records = []
            for index in range(len(CATALOG)):
                latest_record = demo_record(index, slug, store_index, 0)
                if latest_record["category"] not in visible_categories:
                    continue
                current = RetailerVariant.objects.filter(
                    page__source=source,
                    page__external_id=latest_record["external_id"],
                    external_id="standard",
                    is_current=True,
                ).first()
                expected_identity = identity_key(
                    latest_record["category"],
                    latest_record["brand"],
                    latest_record["model"],
                    latest_record["attributes"],
                )
                if current and current.identity_hash != expected_identity:
                    self.stderr.write(
                        f"Preserving changed demo identity: {current.page.external_id}"
                    )
                    # Do not restore the obsolete seed through a future scheduled import either.
                    continue
                existing_times = (
                    set(current.offers.values_list("observations__observed_at", flat=True))
                    if current
                    else set()
                )
                for days_ago in range(6, -1, -1):
                    timestamp = today - timedelta(days=days_ago)
                    if timestamp in existing_times:
                        continue
                    record = demo_record(index, slug, store_index, days_ago)
                    ingest_record(source, record, observed_at=timestamp)
                # Refresh freshness without duplicating today's already-recorded state.
                variants = ingest_record(source, latest_record)
                if not variants:
                    continue
                variant = variants[0]
                if variant.product_id is None and not variant.human_verified:
                    product = create_product_from_variant(variant)
                    if not product.is_demo:
                        raise CommandError("Refusing to modify a non-demo canonical product")
                    product.description = "محصول، فروشندگان و قیمت‌ها برای نمایش عملکرد سامانه ساخته شده‌اند و پیشنهاد خرید واقعی نیستند."
                    product.save(update_fields=["description"])
                latest_records.append(latest_record)
            source.config = {**source.config, "records": latest_records, "demo": True}
            source.save(update_fields=["config"])
            sources.append(source)

        # Two incomplete identities and one complete but unapproved comparison.
        for index, missing_key, suffix in [
            (0, "storage_gb", "missing-storage"),
            (4, "gpu", "missing-gpu"),
            (1, None, "human-review"),
        ]:
            record = demo_record(index, "aria")
            record["external_id"] = f"review-{suffix}"
            record["url"] = f"https://aria.example/review/{suffix}"
            if RetailerVariant.objects.filter(
                page__source=sources[0],
                page__external_id=record["external_id"],
                is_current=True,
            ).exists():
                # Reseeding must preserve source corrections and staff review decisions.
                continue
            if missing_key:
                record["attributes"].pop(missing_key)
                record["title"] = f"{record['brand']} {record['model']} — مشخصات ناقص نمونه"
            variants = ingest_record(sources[0], record, observed_at=today)
            if not variants:
                continue
            variant = variants[0]
            if not variant.product_id and not variant.human_verified:
                if missing_key:
                    match_variant(variant, use_llm=False)
                elif not variant.reviews.filter(status="pending").exists():
                    target = CatalogProduct.objects.get(identity_key=variant.identity_hash)
                    variant.reviews.create(
                        suggested_product=target,
                        reason="demo_operator_review",
                        evidence={
                            "demo": True,
                            "note": "نمونه آماده برای تأیید و بازگردانی اپراتور",
                        },
                    )
                    variant.status = "review"
                    variant.save(update_fields=["status"])

        product = CatalogProduct.objects.filter(is_demo=True, category__slug="phone").first()
        Report.objects.get_or_create(
            product=product,
            store=sources[2].store,
            kind="price",
            message="گزارش نمونه: قیمت این پیشنهاد نیاز به بررسی دارد.",
        )
        for index, product in enumerate(CatalogProduct.objects.filter(is_demo=True).order_by("pk")):
            for visitor in range(max(1, 8 - index // 3)):
                InteractionEvent.objects.get_or_create(
                    product=product,
                    kind="view",
                    day=today.date(),
                    session_hash=f"demo-visitor-{visitor}",
                )
        if options["demo_user"]:
            user, created = get_user_model().objects.get_or_create(
                username="demo_operator",
                defaults={
                    "is_staff": True,
                    "is_superuser": True,
                    "email": "operator@example.invalid",
                },
            )
            if created:
                password = secrets.token_urlsafe(18)
                user.set_password(password)
                user.save(update_fields=["password"])
                path = settings.DATA_DIR / "demo-credentials.txt"
                path.write_text(
                    f"Local demo only\nUsername: demo_operator\nPassword: {password}\n",
                    encoding="utf-8",
                )
                self.stdout.write(f"Generated local credentials saved to {path}")
            else:
                self.stdout.write("demo_operator already exists; its password was not changed.")
        self.stdout.write(
            self.style.SUCCESS(
                "Demo ready: 10 categories, 20 canonical products, 60 matched offers, 3 review examples. "
                "All catalog names, stores and prices are fictional."
            )
        )
