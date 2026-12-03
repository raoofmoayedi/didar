import logging
import uuid
from datetime import timedelta

from celery import shared_task
from celery.result import EagerResult
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from catalog.models import CrawlRun, RetailerVariant, Source
from catalog.services.search_registry import refresh_search_registry
from catalog.services.visibility import live_data

from .crawl_window import crawl_window_open
from .existing_refresh import refresh_wire_limit
from .leases import CrawlLeaseLost, assert_crawl_lease
from .services import crawl_source
from .traffic import traffic_available

logger = logging.getLogger(__name__)
LEASE_SECONDS = 1800
DEFAULT_CRAWL_SOFT_LIMIT = LEASE_SECONDS - 300
MAX_CRAWL_SOFT_LIMIT = 7200
RETRY_SECONDS = 60
MAX_RETRY_SECONDS = 900
MATCH_BATCH_SIZE = 100
MATCH_RECOVERY_LIMIT = 1000


@shared_task
def prune_hidden_catalog_task():
    from catalog.services.retention import prune_hidden_catalog

    if not settings.CATALOG_PRUNE_HIDDEN_ENABLED:
        return {"status": "disabled"}
    return prune_hidden_catalog(apply=True)


def _refresh_budget_available(config):
    if not settings.CRAWL_EXISTING_ONLY:
        return traffic_available()
    return traffic_available(refresh_wire_limit(config) + 1)


@shared_task(soft_time_limit=1200, time_limit=1260)
def discover_phone_merchants():
    from .merchants import discover_merchants

    if settings.CRAWL_EXISTING_ONLY:
        return {"status": "existing_only"}
    if not crawl_window_open():
        return {"status": "outside_window"}
    if not traffic_available():
        return {"status": "traffic_paused"}
    return discover_merchants()


def _available_lease(now):
    return Q(crawl_lease_expires_at__isnull=True) | Q(crawl_lease_expires_at__lte=now)


def _crawl_timing(config):
    """Keep the hard deadline shorter than the corresponding source lease."""
    soft_limit = (
        config.get("crawl_time_limit_seconds", DEFAULT_CRAWL_SOFT_LIMIT)
        if isinstance(config, dict)
        else DEFAULT_CRAWL_SOFT_LIMIT
    )
    if (
        type(soft_limit) is not int
        or not DEFAULT_CRAWL_SOFT_LIMIT <= soft_limit <= MAX_CRAWL_SOFT_LIMIT
    ):
        soft_limit = DEFAULT_CRAWL_SOFT_LIMIT
    return soft_limit, soft_limit + 60, soft_limit + 300


def _raise_eager_failure(result):
    # delay() returns failed EagerResult by default, rather than raising. Inspect
    # this local result only; never wait on an asynchronous broker result here.
    if isinstance(result, EagerResult) and result.failed():
        failure = result.result
        raise failure if isinstance(failure, Exception) else RuntimeError(str(failure))


def _retry_at(retries=0):
    return timezone.now() + timedelta(
        seconds=min(RETRY_SECONDS * 2 ** min(retries, 10), MAX_RETRY_SECONDS)
    )


def _source_retry_at(source_id, retries=0):
    # Eager runs do not retain Celery's retry counter between polling cycles.
    # Count consecutive recorded failures so a broken source cannot be crawled
    # at full speed forever. A successful run resets the backoff, capped at 15m.
    failures = 0
    for status in (
        CrawlRun.objects.filter(source_id=source_id)
        .exclude(status="running")
        .order_by("-pk")
        .values_list("status", flat=True)[:5]
    ):
        if status in {"success", "paused"}:
            break
        failures += 1
    return _retry_at(max(retries, failures - 1))


def _release_lease(source_id, token, *, retry_at=None):
    fields = {"crawl_lease_token": "", "crawl_lease_expires_at": None}
    if retry_at is not None:
        fields["next_crawl_at"] = retry_at
    return Source.objects.filter(pk=source_id, crawl_lease_token=token).update(**fields)


def _mark_matching_failure(source_id, error, *, run_id=None, lease_token=None):
    # Unmatched backlog is independently recoverable every beat. A matching
    # delivery failure must never cause another download of the catalog.
    if run_id is not None:
        with transaction.atomic():
            run = (
                CrawlRun.objects.select_for_update().filter(pk=run_id, source_id=source_id).first()
            )
            if run:
                run.errors = [
                    *run.errors,
                    {"stage": "matching_dispatch", "error": str(error)[:2000]},
                ]
                run.failed += 1
                run.status = "partial" if run.processed else "failed"
                run.save(update_fields=["errors", "failed", "status"])
    logger.error("Matching delivery failed for source %s: %s", source_id, error)


def _pending_ids(source_id):
    return list(
        RetailerVariant.objects.filter(
            page__source_id=source_id,
            is_current=True,
            product__isnull=True,
            human_verified=False,
            status="unmatched",
        )
        .order_by("pk")
        .values_list("pk", flat=True)[:MATCH_RECOVERY_LIMIT]
    )


def _dispatch_pending_matching(source_id, *, run_id=None, lease_token=None):
    from matching.tasks import match_pending_variants

    if not Source.objects.filter(
        live_data("store__"), pk=source_id, enabled=True, store__is_active=True
    ).exists():
        return []
    ids = _pending_ids(source_id)
    errors = []
    for start in range(0, len(ids), MATCH_BATCH_SIZE):
        batch = ids[start : start + MATCH_BATCH_SIZE]
        try:
            _raise_eager_failure(match_pending_variants.delay(variant_ids=batch, limit=len(batch)))
        except Exception as error:
            errors.append(error)
    if errors:
        _mark_matching_failure(source_id, errors[0], run_id=run_id, lease_token=lease_token)
        raise RuntimeError(
            f"matching dispatch failed for source {source_id}: {errors[0]}"
        ) from errors[0]
    return ids


def _finish_abandoned_runs(source_id, now):
    # The caller owns the locked Source row and is taking its next worker lease.
    # No run belonging to the previous owner may continue under that new token.
    for run in CrawlRun.objects.select_for_update().filter(
        source_id=source_id, status="running", finished_at__isnull=True, started_at__lte=now
    ):
        run.errors = [
            *run.errors,
            {
                "stage": "lease_recovery",
                "error": "Previous crawl did not finish before its worker lease was replaced",
            },
        ]
        run.failed += 1
        run.status = "partial" if run.processed else "failed"
        run.finished_at = now
        run.coverage = {
            **run.coverage,
            "complete_within_configured_scope": False,
            "entire_store_catalog_verified": False,
        }
        run.save(update_fields=["errors", "failed", "status", "finished_at", "coverage"])


def _claim_worker_lease(source_id, token=None, *, hard_time_limit=None):
    now = timezone.now()
    with transaction.atomic():
        source = (
            Source.objects.select_for_update(of=("self",))
            .select_related("store")
            .filter(pk=source_id)
            .first()
        )
        if source is None:
            return None, "missing"
        if (
            not source.enabled
            or not source.store.is_active
            or (source.store.is_demo and not settings.CATALOG_DEMO_ENABLED)
            or (
                not settings.CATALOG_CAMERA_ENABLED
                and source.config.get("defaults", {}).get("category") == "camera"
            )
        ):
            if token and source.crawl_lease_token == token:
                _release_lease(source_id, token)
            return source, "disabled"
        if token:
            try:
                assert_crawl_lease(source, token)
            except CrawlLeaseLost:
                return source, "stale_lease"
        elif source.crawl_lease_expires_at and source.crawl_lease_expires_at > now:
            return source, "leased"
        _finish_abandoned_runs(source_id, now)
        # Rotate the enqueue token into a worker token. Duplicate deliveries of
        # the same queued message cannot both claim an already running crawl.
        token = uuid.uuid4().hex
        source.crawl_lease_token = token
        _, _, lease_seconds = _crawl_timing(source.config)
        if (
            type(hard_time_limit) is int
            and DEFAULT_CRAWL_SOFT_LIMIT + 60 <= hard_time_limit <= MAX_CRAWL_SOFT_LIMIT + 60
        ):
            lease_seconds = max(lease_seconds, hard_time_limit + 240)
        source.crawl_lease_expires_at = now + timedelta(seconds=lease_seconds)
        source.save(update_fields=["crawl_lease_token", "crawl_lease_expires_at"])
        source._crawl_lease_token = token
        return source, None


@shared_task(
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    soft_time_limit=DEFAULT_CRAWL_SOFT_LIMIT,
    time_limit=DEFAULT_CRAWL_SOFT_LIMIT + 60,
    max_retries=3,
)
def crawl_source_task(self, source_id, lease_token=None):
    """At-least-once crawl with fencing, bounded retries and independent matching.

    Production prefork workers enforce a hard runtime shorter than the lease.
    Ingestion also fences every write, so an expired/old worker cannot persist
    after takeover even in eager or solo workers without process time limits.
    """
    if not crawl_window_open():
        if lease_token:
            _release_lease(source_id, lease_token)
        return {"source": source_id, "status": "outside_window"}
    try:
        task_limits = self.request.timelimit or (None, None)
        source, skipped = _claim_worker_lease(
            source_id, lease_token, hard_time_limit=task_limits[0]
        )
    except Exception as error:
        if not self.request.called_directly and not self.request.is_eager:
            raise self.retry(
                exc=error,
                args=(source_id,),
                kwargs={"lease_token": lease_token},
                countdown=min(
                    RETRY_SECONDS * 2 ** min(self.request.retries, 10), MAX_RETRY_SECONDS
                ),
            )
        raise
    if skipped:
        return {"source": source.key if source else source_id, "status": skipped}
    token = source._crawl_lease_token
    if not _refresh_budget_available(source.config):
        _release_lease(source_id, token)
        return {"source": source.key, "status": "traffic_paused"}
    result = None
    try:
        result = crawl_source(source)
        current = Source.objects.get(pk=source_id)
        assert_crawl_lease(current, token)
        # Recover earlier failed delivery too, including pages no longer returned
        # by this crawl. Review tasks and human decisions remain untouched.
        transaction.on_commit(
            lambda: _dispatch_pending_matching(
                source_id, run_id=result["run_id"], lease_token=token
            )
        )
        if not self.request.is_eager and not self.request.called_directly:
            try:
                refresh_search_registry()
            except Exception:
                logger.warning(
                    "Could not refresh the searchable specification index", exc_info=True
                )
        if result["failed"] and result.get("status") != "paused":
            if settings.CRAWL_EXISTING_ONLY:
                # The bounded refresh already persisted the regular deadline.
                # Do not redownload the batch on retailer errors or exhausted quota.
                return result
            raise RuntimeError(f"Source {source.key} crawl {result['status']}: {result['errors']}")
    except CrawlLeaseLost:
        logger.warning("Stopped stale crawl worker for source %s", source_id)
        return {"source": source.key, "status": "lease_lost"}
    except Exception as error:
        # crawl_source already saved the regular refresh deadline. Retrying a
        # partial download in its entirety can repeatedly fetch hundreds of
        # successful pages for the sake of just one failing record.
        completed_refresh = result is not None and (
            not result["failed"]
            or result["processed"] > 0
            or result["coverage"].get("fetched_product_pages", 0) > 0
        )
        released = _release_lease(
            source_id,
            token,
            retry_at=None
            if completed_refresh
            else _source_retry_at(source_id, self.request.retries),
        )
        if not released:
            logger.warning(
                "Failed old crawl cannot retry over the new owner of source %s", source_id
            )
            return {"source": source.key, "status": "lease_lost"}
        # Eager Celery retries recurse immediately instead of waiting for the
        # countdown. Persist the retry deadline and let polling resume it later.
        if not completed_refresh and not self.request.called_directly and not self.request.is_eager:
            raise self.retry(
                exc=error,
                args=(source_id,),
                kwargs={"lease_token": None},
                countdown=min(
                    RETRY_SECONDS * 2 ** min(self.request.retries, 10), MAX_RETRY_SECONDS
                ),
            )
        raise
    finally:
        _release_lease(source_id, token)
    return result


@shared_task
def crawl_due_sources(source_ids=None):
    """Claim due sources and recover matching, optionally within an explicit scope.

    None retains the existing full scheduler. An empty scope intentionally does
    no work; callers must not turn an empty approved-site queue into a full crawl.
    """
    scope = Q()
    if source_ids is not None:
        if not isinstance(source_ids, (list, tuple, set, frozenset)) or any(
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 1 <= value <= 9223372036854775807
            for value in source_ids
        ):
            raise ValueError("source_ids must contain positive integer source IDs")
        scope = Q(pk__in=tuple(set(source_ids)))
    now = timezone.now()
    scheduled = []
    attempted = []
    matching_scheduled = []
    errors = []
    due = Source.objects.filter(
        live_data("store__"), scope, enabled=True, store__is_active=True, next_crawl_at__lte=now
    ).filter(_available_lease(now))
    if not crawl_window_open(now) or not traffic_available():
        due = due.none()
    for source_id, config in list(due.order_by("next_crawl_at", "pk").values_list("pk", "config")):
        if not crawl_window_open():
            break
        if (
            not settings.CATALOG_CAMERA_ENABLED
            and config.get("defaults", {}).get("category") == "camera"
        ):
            continue
        if settings.CRAWL_EXISTING_ONLY and not _refresh_budget_available(config):
            continue
        # Eager workers execute the entire crawl inside delay(). A cycle can
        # outlast a lease: each claim needs its own clock, not the cycle's start.
        # Oldest-due ordering also gives neglected sources a turn before retries.
        claimed_at = timezone.now()
        token = uuid.uuid4().hex
        soft_limit, hard_limit, lease_seconds = _crawl_timing(config)
        claimed = (
            Source.objects.filter(
                live_data("store__"),
                pk=source_id,
                enabled=True,
                store__is_active=True,
                next_crawl_at__lte=claimed_at,
            )
            .filter(_available_lease(claimed_at))
            .update(
                crawl_lease_token=token,
                crawl_lease_expires_at=claimed_at + timedelta(seconds=lease_seconds),
            )
        )
        if not claimed:
            continue
        attempted.append(source_id)
        try:
            if soft_limit == DEFAULT_CRAWL_SOFT_LIMIT:
                result = crawl_source_task.delay(source_id, lease_token=token)
            else:
                result = crawl_source_task.apply_async(
                    args=(source_id,),
                    kwargs={"lease_token": token},
                    soft_time_limit=soft_limit,
                    time_limit=hard_limit,
                )
            _raise_eager_failure(result)
            scheduled.append(source_id)
        except Exception as exc:
            _release_lease(source_id, token, retry_at=_retry_at())
            errors.append(f"{source_id}: {exc}")
    backlog = (
        Source.objects.filter(
            live_data("store__"),
            scope,
            enabled=True,
            store__is_active=True,
            pages__variants__is_current=True,
            pages__variants__product__isnull=True,
            pages__variants__human_verified=False,
            pages__variants__status="unmatched",
        )
        .filter(_available_lease(timezone.now()))
        .exclude(pk__in=attempted)
        .values_list("pk", flat=True)
        .distinct()
    )
    for source_id in list(backlog):
        try:
            if _dispatch_pending_matching(source_id):
                matching_scheduled.append(source_id)
        except Exception as exc:
            errors.append(f"{source_id}: {exc}")
    if errors:
        raise RuntimeError("Crawl dispatch failed: " + "; ".join(errors))
    return {"scheduled": scheduled, "matching_scheduled": matching_scheduled}
