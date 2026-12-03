import json
from datetime import timedelta
from io import StringIO

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse
from django.utils import timezone

from catalog.models import (
    CatalogProduct,
    Category,
    CrawlRun,
    Offer,
    RetailerProductPage,
    RetailerVariant,
    Source,
    Store,
)
from ingestion.monitoring import crawl_health

pytestmark = pytest.mark.django_db


@pytest.fixture
def monitored_source(settings):
    settings.CATALOG_DEMO_ENABLED = False
    settings.PRICE_MAX_AGE_HOURS = 48
    now = timezone.now()
    store = Store.objects.create(name="Live store", slug="monitored")
    source = Source.objects.create(
        store=store,
        key="monitored-source",
        next_crawl_at=now + timedelta(hours=5),
        config={"private_setting": "must-not-leak"},
    )
    CrawlRun.objects.create(
        source=source,
        status="success",
        started_at=now - timedelta(hours=1),
        finished_at=now - timedelta(minutes=59),
        processed=10,
        coverage={"complete_within_configured_scope": True},
    )
    return source


def source_codes(report):
    return {issue["code"] for issue in report["sources"][0]["issues"]}


def price(source, suffix, **kwargs):
    category, _ = Category.objects.get_or_create(slug="watch", defaults={"name": "Watch"})
    product = CatalogProduct.objects.create(
        category=category,
        title="Watch " + suffix,
        brand="Brand",
        model=suffix,
        identity_key=suffix,
    )
    page = RetailerProductPage.objects.create(
        source=source, external_id=suffix, url="https://store.test/" + suffix
    )
    variant = RetailerVariant.objects.create(
        page=page,
        category=category,
        external_id=suffix,
        product=product,
        title=product.title,
        brand=product.brand,
        model=suffix,
        identity_hash=suffix,
    )
    return Offer.objects.create(variant=variant, seller=source.store, price_toman=1000, **kwargs)


def test_healthy_report_is_read_only_and_omits_configuration(monitored_source):
    price(monitored_source, "current")
    report = crawl_health()
    assert report["status"] == "ok" and report["alert_count"] == 0
    assert report["sources"][0]["prices"]["current"] == 1
    assert "must-not-leak" not in str(report)
    assert CrawlRun.objects.count() == 1 and Offer.objects.count() == 1


def test_price_age_boundary_future_and_stock_are_not_conflated(monitored_source):
    now = timezone.now()
    price(monitored_source, "boundary", last_seen_at=now - timedelta(hours=48))
    price(monitored_source, "stale", last_seen_at=now - timedelta(hours=48, seconds=1))
    price(monitored_source, "future", last_seen_at=now + timedelta(minutes=6))
    price(
        monitored_source,
        "soldout",
        last_seen_at=now - timedelta(days=5),
        availability="out_of_stock",
    )
    obsolete = price(monitored_source, "obsolete", last_seen_at=now - timedelta(days=5))
    obsolete.variant.is_current = False
    obsolete.variant.save(update_fields=["is_current"])
    report = crawl_health(now=now)
    assert source_codes(report) == {"stale_prices", "future_prices"}
    counts = report["sources"][0]["prices"]
    assert (counts["current"], counts["stale"], counts["future"]) == (1, 1, 1)


def test_disabled_and_demo_sources_do_not_raise_false_alerts(monitored_source):
    monitored_source.enabled = False
    monitored_source.save(update_fields=["enabled"])
    demo = Store.objects.create(name="Demo", slug="demo", is_demo=True)
    Source.objects.create(store=demo, key="demo")
    report = crawl_health()
    assert not report["sources"]
    assert [issue["code"] for issue in report["issues"]] == ["no_sources"]


def test_abandoned_worker_and_late_scheduler_are_detected(monitored_source):
    now = timezone.now()
    monitored_source.next_crawl_at = now - timedelta(hours=1)
    monitored_source.crawl_lease_token = "expired-private-token"
    monitored_source.crawl_lease_expires_at = now - timedelta(minutes=1)
    monitored_source.save()
    CrawlRun.objects.create(source=monitored_source, started_at=now - timedelta(minutes=30))
    report = crawl_health(now=now)
    assert source_codes(report) == {"expired_lease", "overdue", "unfinished_run"}
    assert "expired-private-token" not in str(report)


def test_active_worker_and_initial_scheduler_grace_do_not_alert(monitored_source):
    now = timezone.now()
    monitored_source.next_crawl_at = now - timedelta(hours=1)
    monitored_source.crawl_lease_token = "active-token"
    monitored_source.crawl_lease_expires_at = now + timedelta(minutes=20)
    monitored_source.save()
    CrawlRun.objects.create(source=monitored_source, started_at=now - timedelta(minutes=30))
    assert crawl_health(now=now)["status"] == "ok"
    monitored_source.runs.all().delete()
    monitored_source.crawl_lease_token = ""
    monitored_source.crawl_lease_expires_at = None
    monitored_source.next_crawl_at = now - timedelta(minutes=5)
    monitored_source.save()
    assert crawl_health(now=now)["status"] == "ok"


def test_recent_failure_incomplete_coverage_and_volume_drop(monitored_source):
    now = timezone.now()
    CrawlRun.objects.create(
        source=monitored_source,
        status="partial",
        started_at=now - timedelta(minutes=5),
        finished_at=now - timedelta(minutes=1),
        processed=4,
        failed=1,
        errors=[{"error": "private failure body"}],
        coverage={"complete_within_configured_scope": False},
    )
    report = crawl_health(now=now)
    assert source_codes(report) == {"crawl_failed", "incomplete_scope", "volume_drop"}
    assert "private failure body" not in str(report)


def test_crawl_freshness_uses_source_interval_even_if_next_date_is_wrong(monitored_source):
    now = timezone.now()
    monitored_source.runs.update(
        started_at=now - timedelta(hours=7), finished_at=now - timedelta(hours=7)
    )
    assert "crawl_stale" in source_codes(crawl_health(now=now))


def test_retry_does_not_clear_last_completed_failure(monitored_source):
    now = timezone.now()
    monitored_source.runs.update(status="failed", failed=1)
    monitored_source.crawl_lease_token = "retry-token"
    monitored_source.crawl_lease_expires_at = now + timedelta(minutes=20)
    monitored_source.save()
    CrawlRun.objects.create(source=monitored_source, started_at=now)
    assert "crawl_failed" in source_codes(crawl_health(now=now))


def test_monitoring_alerts_leave_public_liveness_healthy_and_require_staff(
    client, monitored_source
):
    monitored_source.runs.update(status="failed", failed=1)
    assert client.get(reverse("health")).json() == {"status": "ok", "database": "ok"}
    assert client.get(reverse("operations")).status_code == 302
    regular = get_user_model().objects.create_user("regular-monitor")
    client.force_login(regular)
    assert client.get(reverse("operations")).status_code == 403
    regular.is_staff = True
    regular.save(update_fields=["is_staff"])
    response = client.get(reverse("operations"))
    assert response.status_code == 200
    assert response.context["crawl_health"]["status"] == "warning"
    assert "پایش دریافت و تازگی قیمت‌ها" in response.content.decode()
    assert "must-not-leak" not in response.content.decode()


def test_command_has_monitoring_exit_status_and_machine_readable_report(monitored_source):
    stdout = StringIO()
    call_command("check_crawl_health", stdout=stdout)
    assert json.loads(stdout.getvalue())["status"] == "ok"
    monitored_source.runs.update(status="failed", failed=1)
    with pytest.raises(CommandError, match="alert"):
        call_command("check_crawl_health", stdout=StringIO())
    stdout = StringIO()
    call_command("check_crawl_health", report_only=True, stdout=stdout)
    assert json.loads(stdout.getvalue())["status"] == "warning"
