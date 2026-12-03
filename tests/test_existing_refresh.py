from datetime import timedelta

import pytest

from catalog.models import Category, CrawlRun, RetailerProductPage, Source, Store
from ingestion.existing_refresh import failed_refresh_delay
from ingestion.services import crawl_source, ingest_record
from ingestion.tasks import discover_phone_merchants


@pytest.mark.django_db
def test_existing_refresh_rotates_without_discovery_or_new_pages(settings, monkeypatch):
    settings.CRAWL_EXISTING_ONLY = True
    settings.CRAWL_EXISTING_BATCH_SIZE = 2
    Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(name="Existing shop", slug="existing-shop")
    source = Source.objects.create(
        store=store,
        key="existing-shop",
        adapter="jsonld",
        base_url="https://example.com",
        config={
            "discovery": {"catalogs": ["https://example.com/catalog"]},
            "urls": [],
            "cache_images": True,
        },
    )

    def record(i, price=100):
        return {
            "external_id": str(i),
            "url": f"https://example.com/{i}",
            "title": f"Phone {i}",
            "category": "phone",
            "brand": "samsung",
            "model": str(i),
            "variants": [
                {
                    "external_id": "sku",
                    "price": price,
                    "currency": "IRT",
                    "availability": "in_stock",
                }
            ],
        }

    for i in (1, 2, 3):
        ingest_record(source, record(i))
    batches = []

    class FakeCrawler:
        def __init__(self, scoped):
            assert "discovery" not in scoped.config and scoped.config["cache_images"] is False
            assert scoped.config["respect_robots"] is True
            self.urls = scoped.config["urls"]
            self.coverage = {
                "complete_within_configured_scope": True,
                "fetched_product_pages": len(self.urls),
            }
            self.errors = []

        def records(self):
            batches.append(self.urls)
            for url in self.urls:
                yield record(int(url.rsplit("/", 1)[1]), 200)
            yield record(99, 200)

    monkeypatch.setattr("ingestion.services.CrawlerRegistry.get", lambda _: FakeCrawler)
    monkeypatch.setattr(
        "ingestion.services.cache_source_images", lambda _: pytest.fail("Images disabled")
    )
    first = crawl_source(source)
    second = crawl_source(source)
    assert first["processed"] == second["processed"] == 2
    assert first["failed"] == second["failed"] == 1
    assert batches == [
        ["https://example.com/1", "https://example.com/2"],
        ["https://example.com/3", "https://example.com/1"],
    ]
    assert RetailerProductPage.objects.filter(source=source).count() == 3
    source.refresh_from_db()
    assert "discovery" in source.config and source.config["cache_images"] is True
    monkeypatch.setattr(
        "ingestion.merchants.discover_merchants", lambda: pytest.fail("Discovery disabled")
    )
    assert discover_phone_merchants() == {"status": "existing_only"}


@pytest.mark.django_db
def test_existing_refresh_pauses_before_reserving_unaffordable_page(
    settings, tmp_path, monkeypatch
):
    from ingestion.tasks import crawl_due_sources, crawl_source_task

    settings.CRAWL_EXISTING_ONLY = True
    settings.DATA_DIR = tmp_path
    settings.CRAWL_TRAFFIC_DAILY_MIB = 1
    settings.CRAWL_TRAFFIC_MONTHLY_MIB = 2
    store = Store.objects.create(name="Budget shop", slug="budget-shop")
    source = Source.objects.create(
        store=store,
        key="budget-shop",
        base_url="https://example.com",
        config={"max_response_bytes": 2 * 1024 * 1024},
    )
    monkeypatch.setattr(
        "ingestion.tasks.crawl_source", lambda *_: pytest.fail("No budget for page")
    )
    assert crawl_due_sources()["scheduled"] == []
    assert crawl_source_task(source.pk)["status"] == "traffic_paused"
@pytest.mark.django_db
def test_existing_refresh_failure_backoff_resets_after_success():
    store = Store.objects.create(name="Backoff shop", slug="backoff")
    source = Source.objects.create(store=store, key="backoff", interval_minutes=15)
    scope = {"scope": "existing_pages_refresh"}
    first = CrawlRun.objects.create(source=source, status="failed", coverage=scope)
    second = CrawlRun.objects.create(source=source, status="failed", coverage=scope)
    assert failed_refresh_delay(source, first.pk) == 30
    assert failed_refresh_delay(source, second.pk) == 60
    CrawlRun.objects.create(source=source, status="success", coverage=scope)
    third = CrawlRun.objects.create(source=source, status="failed", coverage=scope)
    assert failed_refresh_delay(source, third.pk) == 30


@pytest.mark.django_db
def test_failed_existing_refresh_records_backoff_without_new_downloads(settings, monkeypatch):
    settings.CRAWL_EXISTING_ONLY = True
    Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(name="Failure shop", slug="failure-shop")
    source = Source.objects.create(
        store=store, key="failure-shop", adapter="jsonld",
        base_url="https://example.com", interval_minutes=15,
    )
    ingest_record(source, {
        "external_id": "1", "url": "https://example.com/1", "title": "Phone 1",
        "category": "phone", "brand": "samsung", "model": "1",
        "variants": [{"external_id": "sku", "price": 100, "currency": "IRT"}],
    })

    class FailedCrawler:
        coverage = {"complete_within_configured_scope": False}
        errors = [{"error": "Source hostname cannot be resolved"}]

        def __init__(self, scoped):
            assert len(scoped.config["urls"]) == 1

        def records(self):
            return iter(())

    monkeypatch.setattr("ingestion.services.CrawlerRegistry.get", lambda _: FailedCrawler)
    result = crawl_source(source)
    source.refresh_from_db()
    run = CrawlRun.objects.get(pk=result["run_id"])
    assert result["status"] == "failed"
    assert run.coverage["failure_backoff_minutes"] == 30
    assert source.next_crawl_at == run.finished_at + timedelta(minutes=30)


