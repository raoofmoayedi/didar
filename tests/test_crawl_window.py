from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from catalog.models import CrawlRun, Source, Store
from ingestion.crawl_window import CrawlWindowClosed, crawl_window_open
from ingestion.http import SafeHTTPClient
from ingestion.services import crawl_source
from ingestion.tasks import crawl_due_sources, crawl_source_task


@pytest.mark.parametrize(
    ("now", "allowed"),
    [
        (datetime(2026, 12, 1, 20, 29, 59, tzinfo=UTC), False),  # 23:59:59
        (datetime(2026, 12, 1, 20, 30, tzinfo=UTC), True),  # 00:00
        (datetime(2026, 12, 2, 2, 29, 59, tzinfo=UTC), True),  # 05:59:59
        (datetime(2026, 12, 2, 2, 30, tzinfo=UTC), False),  # 06:00
        (datetime(2026, 12, 2, 12, 0, tzinfo=UTC), False),
    ],
)
def test_night_window_uses_tehran_time(settings, now, allowed):
    settings.CRAWL_NIGHT_ONLY = True
    assert crawl_window_open(now) is allowed


@pytest.mark.django_db
def test_scheduler_worker_and_manual_crawl_do_not_fetch_during_day(settings, monkeypatch):
    settings.CRAWL_NIGHT_ONLY = True
    noon = datetime(2026, 12, 2, 8, 30, tzinfo=UTC)
    monkeypatch.setattr("ingestion.crawl_window.timezone.now", lambda: noon)
    store = Store.objects.create(name="Night shop", slug="night-shop")
    source = Source.objects.create(
        store=store, key="night-shop", base_url="https://shop.example", next_crawl_at=noon
    )
    dispatch = Mock(side_effect=AssertionError("Daytime crawl was scheduled"))
    monkeypatch.setattr("ingestion.tasks.crawl_source_task.delay", dispatch)
    monkeypatch.setattr(
        "ingestion.tasks.traffic_available", Mock(side_effect=AssertionError("Daytime request"))
    )
    assert crawl_due_sources()["scheduled"] == []
    dispatch.assert_not_called()
    source.crawl_lease_token = "queued"
    source.crawl_lease_expires_at = noon + timedelta(minutes=10)
    source.save(update_fields=["crawl_lease_token", "crawl_lease_expires_at"])
    assert crawl_source_task(source.pk, lease_token="queued")["status"] == "outside_window"
    source.refresh_from_db()
    assert source.crawl_lease_token == ""
    assert source.crawl_lease_expires_at is None
    assert source.next_crawl_at == noon
    assert crawl_source(source)["status"] == "outside_window"
    assert not CrawlRun.objects.exists()


def test_http_guard_stops_before_network_and_reservation(settings, monkeypatch):
    settings.CRAWL_NIGHT_ONLY = True
    reserve = Mock(side_effect=AssertionError("Reserved daytime traffic"))
    monkeypatch.setattr("ingestion.http.reserve_request", reserve)
    client = SafeHTTPClient(Mock(config={"timeout_seconds": 10}))
    fetch = Mock(side_effect=AssertionError("Started daytime HTTP"))
    monkeypatch.setattr(client, "_get", fetch)
    for instant in (
        datetime(2026, 12, 2, 10, 0, tzinfo=UTC),
        datetime(2026, 12, 2, 2, 29, 55, tzinfo=UTC),
    ):
        monkeypatch.setattr("ingestion.crawl_window.timezone.now", lambda: instant)
        with pytest.raises(CrawlWindowClosed):
            client.get("https://shop.example/item")
    fetch.assert_not_called()
    reserve.assert_not_called()


@pytest.mark.django_db
def test_due_source_is_dispatched_during_the_night(settings, monkeypatch):
    settings.CRAWL_NIGHT_ONLY = True
    settings.CRAWL_EXISTING_ONLY = False
    night = datetime(2026, 12, 1, 21, 30, tzinfo=UTC)
    monkeypatch.setattr("ingestion.crawl_window.timezone.now", lambda: night)
    store = Store.objects.create(name="Night shop", slug="night-shop")
    source = Source.objects.create(
        store=store, key="night-shop", base_url="https://shop.example", next_crawl_at=night
    )
    dispatch = Mock()
    monkeypatch.setattr("ingestion.tasks.crawl_source_task.delay", dispatch)
    monkeypatch.setattr("ingestion.tasks.traffic_available", lambda: True)
    assert crawl_due_sources()["scheduled"] == [source.pk]
    source.refresh_from_db()
    assert source.crawl_lease_token
    dispatch.assert_called_once_with(source.pk, lease_token=source.crawl_lease_token)


@pytest.mark.django_db
def test_cutoff_pauses_run_without_advancing_nightly_refresh(settings, monkeypatch):
    settings.CRAWL_NIGHT_ONLY = True
    settings.CRAWL_EXISTING_ONLY = False
    night = datetime(2026, 12, 2, 2, 29, tzinfo=UTC)
    monkeypatch.setattr("ingestion.crawl_window.timezone.now", lambda: night)
    store = Store.objects.create(name="Night shop", slug="night-shop")
    source = Source.objects.create(
        store=store, key="night-shop", base_url="https://shop.example", next_crawl_at=night
    )

    class PausedCrawler:
        coverage = {"complete_within_configured_scope": False}
        errors = []

        def __init__(self, source):
            pass

        def records(self):
            raise CrawlWindowClosed("Window ended")

    monkeypatch.setattr("ingestion.services.CrawlerRegistry.get", lambda _: PausedCrawler)
    result = crawl_source(source)
    assert result["status"] == "paused"
    assert result["failed"] == 0
    assert result["coverage"]["crawl_window_closed"] is True
    assert CrawlRun.objects.get().status == "paused"
    source.refresh_from_db()
    assert source.next_crawl_at == night
