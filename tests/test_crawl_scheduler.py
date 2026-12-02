"""Scheduler delivery recovery and a real loopback HTTP-to-review integration."""

import json
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock

import pytest
from celery.result import EagerResult
from django.utils import timezone

from catalog.models import (
    Category,
    CrawlRun,
    Offer,
    PageSnapshot,
    PriceObservation,
    ReviewTask,
    Source,
    SourceVariant,
    Store,
)
from ingestion.services import ingest_record
from ingestion.tasks import crawl_due_sources, crawl_source_task


@pytest.fixture
def local_shop():
    state = {"requests": [], "pages": {}}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state["requests"].append(self.path)
            status, body = state["pages"].get(self.path, (404, "missing"))
            payload = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.05), daemon=True)
    worker.start()
    state["base_url"] = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()
    server.server_close()
    worker.join(timeout=2)


def product_page(*, storage=True):
    properties = [{"@type": "PropertyValue", "name": "package", "value": "standard"}]
    if storage:
        properties.append({"@type": "PropertyValue", "name": "storage_gb", "value": 256})
    product = {
        "@context": "https://schema.org",
        "@type": "Product",
        "sku": "complete" if storage else "missing",
        "name": "Samsung Galaxy S24",
        "brand": {"name": "Samsung"},
        "model": "Galaxy S24",
        "additionalProperty": properties,
        "offers": {
            "@type": "Offer",
            "price": "50000000",
            "priceCurrency": "IRT",
            "availability": "https://schema.org/InStock",
            "itemCondition": "https://schema.org/NewCondition",
        },
    }
    return '<html><script type="application/ld+json">' + json.dumps(product) + "</script></html>"


@pytest.fixture
def scheduler_source(db, settings):
    settings.CATALOG_DEMO_ENABLED = True
    Category.objects.get_or_create(slug="phone", defaults={"name": "Phone"})
    store = Store.objects.create(slug="scheduler-store", name="Scheduler store", is_demo=True)
    return Source.objects.create(
        store=store,
        key="scheduler-source",
        adapter="inline",
        base_url="https://scheduler.example",
        config={"records": []},
        interval_minutes=360,
        next_crawl_at=timezone.now() - timedelta(minutes=1),
    )


def inline_record(source, suffix="one"):
    return {
        "external_id": suffix,
        "url": source.base_url + "/" + suffix,
        "title": "Samsung Galaxy S24",
        "category": "phone",
        "brand": "Samsung",
        "model": "Galaxy S24",
        "attributes": {"package": "standard"},
        "variants": [
            {
                "external_id": suffix,
                "price": 50000000,
                "currency": "IRT",
                "condition": "new",
                "availability": "in_stock",
            }
        ],
    }


@pytest.mark.django_db(transaction=True)
def test_real_local_http_ingestion_delivers_bounded_variants_to_matching(
    local_shop, scheduler_source, settings, monkeypatch, tmp_path
):
    from matching.tasks import match_pending_variants

    settings.LLM_API_KEY, settings.MODEL_PATH = "", tmp_path / "not-trained.joblib"
    unrelated = Source.objects.create(
        store=scheduler_source.store,
        key="unrelated",
        adapter="inline",
        base_url="https://unrelated.example",
    )
    outside = ingest_record(unrelated, inline_record(unrelated))[0]
    local_shop["pages"] = {
        "/complete": (200, product_page()),
        "/missing": (200, product_page(storage=False)),
    }
    scheduler_source.base_url = local_shop["base_url"]
    scheduler_source.adapter = "jsonld"
    scheduler_source.allow_private_hosts = True
    scheduler_source.config = {
        "urls": [local_shop["base_url"] + "/complete", local_shop["base_url"] + "/missing"],
        "defaults": {"category": "phone", "registration": "registered"},
        "timeout_seconds": 2,
        "retries": 0,
    }
    scheduler_source.save()
    deliveries = []

    def execute_matching(**kwargs):
        deliveries.append(kwargs)
        return match_pending_variants.apply(kwargs=kwargs, throw=True)

    monkeypatch.setattr("matching.tasks.match_pending_variants.delay", execute_matching)
    result = crawl_source_task(scheduler_source.pk)
    assert result["status"] == "success" and result["processed"] == 2
    assert local_shop["requests"] == ["/complete", "/missing"]
    assert set(deliveries[0]["variant_ids"]) == set(result["variant_ids"])
    assert outside.pk not in deliveries[0]["variant_ids"]
    assert PageSnapshot.objects.filter(page__source=scheduler_source).count() == 2
    assert (
        PriceObservation.objects.filter(offer__variant__page__source=scheduler_source).count() == 2
    )
    assert (
        Offer.objects.filter(variant__page__source=scheduler_source, price_toman=50000000).count()
        == 2
    )
    assert set(
        ReviewTask.objects.filter(variant_id__in=result["variant_ids"]).values_list(
            "reason", flat=True
        )
    ) == {"missing_identity", "no_candidates"}
    outside.refresh_from_db()
    assert outside.status == "unmatched" and not outside.reviews.exists()


@pytest.mark.django_db(transaction=True)
def test_matching_dispatch_failure_is_visible_without_recrawling(scheduler_source, monkeypatch):
    scheduler_source.config = {"records": [inline_record(scheduler_source)]}
    scheduler_source.save()
    monkeypatch.setattr(
        "matching.tasks.match_pending_variants.delay",
        Mock(side_effect=ConnectionError("broker unavailable")),
    )
    with pytest.raises(RuntimeError, match="matching"):
        crawl_source_task(scheduler_source.pk)
    scheduler_source.refresh_from_db()
    run = CrawlRun.objects.get()
    assert scheduler_source.next_crawl_at == run.finished_at + timedelta(
        minutes=scheduler_source.interval_minutes
    )
    assert run.status == "partial" and any(
        error.get("stage") == "matching_dispatch" for error in run.errors
    )
    assert SourceVariant.objects.filter(status="unmatched").count() == 1


@pytest.mark.django_db
def test_partial_crawl_keeps_normal_refresh_interval(scheduler_source):
    scheduler_source.config = {"records": [inline_record(scheduler_source), {"malformed": True}]}
    scheduler_source.save()
    with pytest.raises(RuntimeError, match="partial"):
        crawl_source_task(scheduler_source.pk)
    scheduler_source.refresh_from_db()
    run = CrawlRun.objects.get()
    assert scheduler_source.next_crawl_at == run.finished_at + timedelta(
        minutes=scheduler_source.interval_minutes
    )
    assert run.status == "partial"


@pytest.mark.django_db(transaction=True)
def test_async_partial_crawl_does_not_retry_entire_catalog(scheduler_source, monkeypatch):
    scheduler_source.config = {"records": [inline_record(scheduler_source), {"malformed": True}]}
    scheduler_source.save()
    retry = Mock()
    monkeypatch.setattr(crawl_source_task, "retry", retry)
    crawl_source_task.push_request(called_directly=False, is_eager=False, retries=0)
    try:
        with pytest.raises(RuntimeError, match="partial"):
            crawl_source_task.run(scheduler_source.pk)
    finally:
        crawl_source_task.pop_request()
    retry.assert_not_called()
    scheduler_source.refresh_from_db()
    run = CrawlRun.objects.get()
    assert scheduler_source.next_crawl_at == run.finished_at + timedelta(
        minutes=scheduler_source.interval_minutes
    )


@pytest.mark.django_db
def test_pending_matching_backlog_is_recovered_even_when_crawl_is_not_due(
    scheduler_source, monkeypatch
):
    pending = ingest_record(scheduler_source, inline_record(scheduler_source))[0]
    scheduler_source.next_crawl_at = timezone.now() + timedelta(days=1)
    scheduler_source.save(update_fields=["next_crawl_at"])
    dispatch = Mock()
    monkeypatch.setattr("matching.tasks.match_pending_variants.delay", dispatch)
    assert crawl_due_sources()["scheduled"] == []
    dispatch.assert_called_once_with(variant_ids=[pending.pk], limit=1)


@pytest.mark.django_db
def test_eager_failed_crawl_is_not_reported_as_successfully_scheduled(
    scheduler_source, monkeypatch
):
    failure = EagerResult("failed-task", RuntimeError("worker failed"), "FAILURE")
    monkeypatch.setattr("ingestion.tasks.crawl_source_task.delay", Mock(return_value=failure))
    with pytest.raises(RuntimeError, match="worker failed"):
        crawl_due_sources()


@pytest.mark.django_db
def test_disabled_and_missing_worker_targets_are_honest_skips(scheduler_source):
    scheduler_source.enabled = False
    scheduler_source.save(update_fields=["enabled"])
    assert crawl_source_task(scheduler_source.pk)["status"] == "disabled"
    assert crawl_source_task(scheduler_source.pk + 9999)["status"] == "missing"
    assert not CrawlRun.objects.exists()


@pytest.mark.django_db
def test_expired_queue_lease_is_replaced_and_old_message_is_fenced(scheduler_source, monkeypatch):
    dispatch = Mock()
    monkeypatch.setattr("ingestion.tasks.crawl_source_task.delay", dispatch)
    assert crawl_due_sources()["scheduled"] == [scheduler_source.pk]
    scheduler_source.refresh_from_db()
    old_token = scheduler_source.crawl_lease_token
    assert crawl_due_sources()["scheduled"] == []
    Source.objects.filter(pk=scheduler_source.pk).update(
        crawl_lease_expires_at=timezone.now() - timedelta(seconds=1)
    )
    assert crawl_due_sources()["scheduled"] == [scheduler_source.pk]
    scheduler_source.refresh_from_db()
    assert scheduler_source.crawl_lease_token != old_token
    assert crawl_source_task(scheduler_source.pk, lease_token=old_token)["status"] == "stale_lease"
    assert not CrawlRun.objects.exists()


@pytest.mark.django_db
def test_duplicate_delivery_cannot_share_the_running_worker_lease(scheduler_source, monkeypatch):
    queue_token = "queued-token"
    Source.objects.filter(pk=scheduler_source.pk).update(
        crawl_lease_token=queue_token, crawl_lease_expires_at=timezone.now() + timedelta(minutes=30)
    )
    nested = []

    def run_once(source):
        assert source._crawl_lease_token != queue_token
        nested.append(crawl_source_task(source.pk, lease_token=queue_token))
        return {
            "source": source.key,
            "run_id": None,
            "failed": 0,
            "status": "success",
            "errors": [],
        }

    crawler = Mock(side_effect=run_once)
    monkeypatch.setattr("ingestion.tasks.crawl_source", crawler)
    assert crawl_source_task(scheduler_source.pk, lease_token=queue_token)["status"] == "success"
    assert nested[0]["status"] == "stale_lease" and crawler.call_count == 1
    scheduler_source.refresh_from_db()
    assert (
        scheduler_source.crawl_lease_token == "" and scheduler_source.crawl_lease_expires_at is None
    )


@pytest.mark.django_db
def test_old_worker_finally_cannot_clear_a_newer_lease(scheduler_source, monkeypatch):
    replacement_expiry = timezone.now() + timedelta(minutes=30)

    def taken_over(source):
        Source.objects.filter(pk=source.pk).update(
            crawl_lease_token="replacement", crawl_lease_expires_at=replacement_expiry
        )
        return {
            "source": source.key,
            "run_id": None,
            "failed": 0,
            "status": "success",
            "errors": [],
        }

    monkeypatch.setattr("ingestion.tasks.crawl_source", taken_over)
    assert crawl_source_task(scheduler_source.pk)["status"] == "lease_lost"
    scheduler_source.refresh_from_db()
    assert scheduler_source.crawl_lease_token == "replacement"
    assert scheduler_source.crawl_lease_expires_at == replacement_expiry


@pytest.mark.django_db
def test_expired_worker_cannot_persist_after_takeover(scheduler_source):
    from ingestion.leases import CrawlLeaseLost

    scheduler_source._crawl_lease_token = "expired-worker"
    Source.objects.filter(pk=scheduler_source.pk).update(
        crawl_lease_token="new-worker",
        crawl_lease_expires_at=timezone.now() + timedelta(minutes=30),
    )
    with pytest.raises(CrawlLeaseLost):
        ingest_record(scheduler_source, inline_record(scheduler_source))
    assert not SourceVariant.objects.exists() and not PageSnapshot.objects.exists()


@pytest.mark.django_db
def test_old_unmatched_records_are_dispatched_even_if_current_crawl_returns_no_page(
    scheduler_source, monkeypatch, django_capture_on_commit_callbacks
):
    pending = ingest_record(scheduler_source, inline_record(scheduler_source, "old-page"))[0]
    dispatch = Mock()
    monkeypatch.setattr("matching.tasks.match_pending_variants.delay", dispatch)
    with django_capture_on_commit_callbacks(execute=True):
        result = crawl_source_task(scheduler_source.pk)
    assert result["variant_ids"] == []
    dispatch.assert_called_once_with(variant_ids=[pending.pk], limit=1)


@pytest.mark.django_db
def test_review_and_human_decisions_are_not_requeued_by_backlog_recovery(
    scheduler_source, monkeypatch
):
    review = ingest_record(scheduler_source, inline_record(scheduler_source, "review"))[0]
    human = ingest_record(scheduler_source, inline_record(scheduler_source, "human"))[0]
    SourceVariant.objects.filter(pk=review.pk).update(status="review")
    SourceVariant.objects.filter(pk=human.pk).update(human_verified=True)
    scheduler_source.next_crawl_at = timezone.now() + timedelta(days=1)
    scheduler_source.save(update_fields=["next_crawl_at"])
    dispatch = Mock()
    monkeypatch.setattr("matching.tasks.match_pending_variants.delay", dispatch)
    assert crawl_due_sources()["matching_scheduled"] == []
    dispatch.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_eager_failure_defers_retry_instead_of_recursively_recrawling(scheduler_source):
    scheduler_source.adapter = "missing-adapter"
    scheduler_source.save(update_fields=["adapter"])
    result = crawl_source_task.apply(args=[scheduler_source.pk], throw=False)
    assert result.failed()
    # Celery's eager apply() executes retry signatures immediately, ignoring
    # countdown. The next scheduler cycle must perform the next attempt instead.
    assert CrawlRun.objects.filter(source=scheduler_source, status="failed").count() == 1
    scheduler_source.refresh_from_db()
    assert (
        scheduler_source.crawl_lease_token == "" and scheduler_source.crawl_lease_expires_at is None
    )
    assert scheduler_source.next_crawl_at < timezone.now() + timedelta(minutes=16)
    assert crawl_source_task.acks_late and crawl_source_task.reject_on_worker_lost
    assert crawl_source_task.soft_time_limit < crawl_source_task.time_limit < 1800


@pytest.mark.django_db
def test_expanded_source_gets_longer_task_deadline_and_matching_lease(
    scheduler_source, monkeypatch
):
    from ingestion.tasks import _claim_worker_lease

    scheduler_source.config = {
        **scheduler_source.config, "crawl_time_limit_seconds": 3600
    }
    scheduler_source.save(update_fields=["config"])
    now = timezone.now()
    monkeypatch.setattr("ingestion.tasks.timezone.now", lambda: now)
    dispatch = Mock()
    monkeypatch.setattr("ingestion.tasks.crawl_source_task.apply_async", dispatch)
    assert crawl_due_sources([scheduler_source.pk])["scheduled"] == [scheduler_source.pk]
    scheduler_source.refresh_from_db()
    token = scheduler_source.crawl_lease_token
    assert scheduler_source.crawl_lease_expires_at == now + timedelta(seconds=3900)
    dispatch.assert_called_once_with(
        args=(scheduler_source.pk,),
        kwargs={"lease_token": token},
        soft_time_limit=3600,
        time_limit=3660,
    )
    # Even if a previously queued message carries a longer hard deadline than
    # the current source setting, the worker lease still covers that deadline.
    Source.objects.filter(pk=scheduler_source.pk).update(config={"records": []})
    source, skipped = _claim_worker_lease(
        scheduler_source.pk, token, hard_time_limit=3660
    )
    assert skipped is None
    assert source.crawl_lease_expires_at == now + timedelta(seconds=3900)


@pytest.mark.django_db
def test_late_sources_get_a_fresh_lease_after_a_long_eager_crawl(scheduler_source, monkeypatch):
    from ingestion.tasks import LEASE_SECONDS, _claim_worker_lease, _release_lease

    second = Source.objects.create(
        store=scheduler_source.store,
        key="second",
        adapter="inline",
        base_url="https://second.example",
        next_crawl_at=timezone.now(),
    )
    clock = [timezone.now()]
    monkeypatch.setattr("ingestion.tasks.timezone.now", lambda: clock[0])
    seen = []

    def execute(source_id, lease_token):
        source, skipped = _claim_worker_lease(source_id, lease_token)
        assert skipped is None
        assert source.crawl_lease_expires_at == clock[0] + timedelta(seconds=LEASE_SECONDS)
        seen.append(source_id)
        _release_lease(source_id, source._crawl_lease_token)
        clock[0] += timedelta(seconds=LEASE_SECONDS + 1)

    monkeypatch.setattr("ingestion.tasks.crawl_source_task.delay", execute)
    assert crawl_due_sources()["scheduled"] == [scheduler_source.pk, second.pk]
    assert seen == [scheduler_source.pk, second.pk]


@pytest.mark.django_db
def test_oldest_due_source_is_dispatched_before_a_recent_retry(scheduler_source, monkeypatch):
    older = Source.objects.create(
        store=scheduler_source.store,
        key="neglected",
        adapter="inline",
        base_url="https://neglected.example",
        next_crawl_at=timezone.now() - timedelta(days=1),
    )
    dispatch = Mock()
    monkeypatch.setattr("ingestion.tasks.crawl_source_task.delay", dispatch)
    assert crawl_due_sources()["scheduled"] == [older.pk, scheduler_source.pk]


@pytest.mark.django_db(transaction=True)
def test_async_worker_still_requests_a_delayed_retry(scheduler_source, monkeypatch):
    from celery.exceptions import Retry

    scheduler_source.adapter = "missing-adapter"
    scheduler_source.save(update_fields=["adapter"])
    retry = Mock(side_effect=Retry())
    monkeypatch.setattr(crawl_source_task, "retry", retry)
    crawl_source_task.push_request(called_directly=False, is_eager=False, retries=1)
    try:
        with pytest.raises(Retry):
            crawl_source_task.run(scheduler_source.pk)
    finally:
        crawl_source_task.pop_request()
    assert retry.call_args.kwargs["countdown"] == 120
    assert CrawlRun.objects.filter(source=scheduler_source).count() == 1
    scheduler_source.refresh_from_db()
    assert not scheduler_source.crawl_lease_token


@pytest.mark.django_db
def test_retry_backoff_survives_polling_cycles_and_resets_on_success(scheduler_source):
    from ingestion.tasks import _source_retry_at

    for failures, seconds in enumerate([60, 120, 240, 480, 900, 900], 1):
        CrawlRun.objects.create(
            source=scheduler_source, status="failed", finished_at=timezone.now()
        )
        remaining = (_source_retry_at(scheduler_source.pk) - timezone.now()).total_seconds()
        assert seconds - 1 < remaining <= seconds
    CrawlRun.objects.create(source=scheduler_source, status="success", finished_at=timezone.now())
    assert 59 < (_source_retry_at(scheduler_source.pk) - timezone.now()).total_seconds() <= 60


@pytest.mark.django_db
def test_broker_dispatch_failure_releases_only_its_own_queue_lease(scheduler_source, monkeypatch):
    monkeypatch.setattr(
        "ingestion.tasks.crawl_source_task.delay", Mock(side_effect=ConnectionError("broker down"))
    )
    with pytest.raises(RuntimeError, match="broker down"):
        crawl_due_sources()
    scheduler_source.refresh_from_db()
    assert (
        scheduler_source.crawl_lease_token == "" and scheduler_source.crawl_lease_expires_at is None
    )
    assert timezone.now() < scheduler_source.next_crawl_at < timezone.now() + timedelta(minutes=2)


@pytest.mark.django_db
def test_recovered_worker_finalizes_only_abandoned_source_runs(scheduler_source):
    from ingestion.tasks import _claim_worker_lease

    stale = CrawlRun.objects.create(
        source=scheduler_source,
        started_at=timezone.now() - timedelta(hours=1),
        processed=2,
        coverage={"scope": "sitemap", "complete_within_configured_scope": True},
    )
    completed = CrawlRun.objects.create(
        source=scheduler_source, status="success", finished_at=timezone.now()
    )
    unrelated_source = Source.objects.create(
        store=scheduler_source.store, key="other-worker", base_url="https://other.example"
    )
    unrelated = CrawlRun.objects.create(source=unrelated_source)
    Source.objects.filter(pk=scheduler_source.pk).update(
        crawl_lease_token="dead-worker",
        crawl_lease_expires_at=timezone.now() - timedelta(seconds=1),
    )
    source, skipped = _claim_worker_lease(scheduler_source.pk)
    assert skipped is None and source._crawl_lease_token != "dead-worker"
    stale.refresh_from_db()
    assert stale.status == "partial" and stale.failed == 1 and stale.finished_at
    assert stale.errors[-1]["stage"] == "lease_recovery"
    assert stale.coverage == {
        "scope": "sitemap",
        "complete_within_configured_scope": False,
        "entire_store_catalog_verified": False,
    }
    completed.refresh_from_db()
    unrelated.refresh_from_db()
    assert completed.status == "success" and unrelated.status == "running"


@pytest.mark.django_db
def test_duplicate_claim_does_not_finalize_active_worker_run(scheduler_source):
    from ingestion.tasks import _claim_worker_lease

    source, skipped = _claim_worker_lease(scheduler_source.pk)
    assert skipped is None
    active = CrawlRun.objects.create(source=source)
    assert _claim_worker_lease(source.pk)[1] == "leased"
    assert _claim_worker_lease(source.pk, "wrong-token")[1] == "stale_lease"
    active.refresh_from_db()
    assert active.status == "running" and active.finished_at is None and active.failed == 0


@pytest.mark.django_db
def test_late_worker_completion_cannot_overwrite_abandoned_run(scheduler_source, monkeypatch):
    from ingestion.tasks import _claim_worker_lease

    class TakeoverCrawler:
        errors = []
        coverage = {"scope": "explicit_urls", "complete_within_configured_scope": True}

        def __init__(self, source):
            self.source = source

        def records(self):
            Source.objects.filter(pk=self.source.pk).update(
                crawl_lease_expires_at=timezone.now() - timedelta(seconds=1)
            )
            assert _claim_worker_lease(self.source.pk)[1] is None
            return iter(())

    monkeypatch.setattr("ingestion.services.CrawlerRegistry.get", lambda _: TakeoverCrawler)
    assert crawl_source_task(scheduler_source.pk)["status"] == "lease_lost"
    run = CrawlRun.objects.get(source=scheduler_source)
    assert run.status == "failed" and run.finished_at
    assert run.errors[-1]["stage"] == "lease_recovery"
    assert run.coverage["complete_within_configured_scope"] is False
