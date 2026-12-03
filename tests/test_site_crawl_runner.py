import json
from datetime import timedelta
from io import StringIO
from unittest.mock import Mock, call

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from catalog.models import (
    Category,
    RetailerProductPage,
    RetailerVariant,
    SiteSuggestion,
    Source,
    Store,
)
from ingestion.tasks import crawl_due_sources

pytestmark = pytest.mark.django_db
COMMAND_MODULE = "ingestion.management.commands.run_site_crawls"


@pytest.fixture(autouse=True)
def runner_environment(monkeypatch, settings):
    settings.CATALOG_DEMO_ENABLED = False
    # A real command runs outside pytest's enclosing atomic DB transaction.
    monkeypatch.setattr(f"{COMMAND_MODULE}.close_old_connections", lambda: None)
    monkeypatch.setattr(
        "ingestion.http.SafeHTTPClient.get", Mock(side_effect=AssertionError("No network in tests"))
    )
    monkeypatch.setattr(
        "ingestion.merchants.discover_merchants",
        Mock(side_effect=AssertionError("Approved-site runner must not discover merchants")),
    )


@pytest.fixture
def source_factory():
    def create(key, *, due=True, enabled=True, active=True, demo=False, approved=False):
        store = Store.objects.create(name=key, slug=key, is_active=active, is_demo=demo)
        source = Source.objects.create(
            store=store,
            key=key,
            base_url=f"https://{key}.ir",
            enabled=enabled,
            next_crawl_at=timezone.now() + timedelta(hours=-1 if due else 1),
        )
        if approved:
            SiteSuggestion.objects.create(
                name=key,
                url=source.base_url + "/",
                origin=source.base_url,
                domain_key=f"{key}.ir",
                status="approved",
                source=source,
                reviewed_at=timezone.now(),
            )
        return source

    return create


def unmatched(source):
    category, _ = Category.objects.get_or_create(slug="phone", defaults={"name": "Phone"})
    page = RetailerProductPage.objects.create(
        source=source, external_id="one", url=source.base_url + "/one"
    )
    return RetailerVariant.objects.create(
        page=page,
        external_id="one",
        category=category,
        title="Phone",
        brand="Samsung",
        model="S24",
        attributes={},
        identity_hash="a" * 64,
    )


def test_explicit_scope_limits_due_crawl_without_affecting_legacy_sources(
    source_factory, monkeypatch
):
    inside = source_factory("inside")
    outside = source_factory("outside")
    dispatch = Mock()
    monkeypatch.setattr("ingestion.tasks.crawl_source_task.delay", dispatch)
    result = crawl_due_sources(source_ids=[inside.pk, inside.pk])
    assert result == {"scheduled": [inside.pk], "matching_scheduled": []}
    dispatch.assert_called_once()
    assert dispatch.call_args.args == (inside.pk,)
    outside.refresh_from_db()
    assert not outside.crawl_lease_token


def test_no_scope_preserves_existing_scheduler_behavior(source_factory, monkeypatch):
    first = source_factory("first")
    second = source_factory("second")
    dispatch = Mock()
    monkeypatch.setattr("ingestion.tasks.crawl_source_task.delay", dispatch)
    assert set(crawl_due_sources()["scheduled"]) == {first.pk, second.pk}
    assert dispatch.call_count == 2


def test_empty_scope_never_falls_back_to_all_crawls_or_matching(source_factory, monkeypatch):
    source_factory("due")
    unmatched(source_factory("backlog", due=False))
    dispatch = Mock()
    matching = Mock()
    monkeypatch.setattr("ingestion.tasks.crawl_source_task.delay", dispatch)
    monkeypatch.setattr("ingestion.tasks._dispatch_pending_matching", matching)
    assert crawl_due_sources(source_ids=[]) == {"scheduled": [], "matching_scheduled": []}
    dispatch.assert_not_called()
    matching.assert_not_called()


def test_explicit_scope_also_limits_matching_backlog(source_factory, monkeypatch):
    inside = source_factory("inside-backlog", due=False)
    outside = source_factory("outside-backlog", due=False)
    unmatched(inside)
    unmatched(outside)
    matching = Mock(return_value=[1])
    monkeypatch.setattr("ingestion.tasks._dispatch_pending_matching", matching)
    result = crawl_due_sources(source_ids=[inside.pk])
    assert result == {"scheduled": [], "matching_scheduled": [inside.pk]}
    matching.assert_called_once_with(inside.pk)


@pytest.mark.parametrize("source_ids", ["1", 1, [True], ["1"], [0], [-1], [1.5], [2**63]])
def test_scheduler_rejects_invalid_scope_before_dispatch(source_ids, monkeypatch):
    dispatch = Mock()
    monkeypatch.setattr("ingestion.tasks.crawl_source_task.delay", dispatch)
    with pytest.raises(ValueError, match="positive integer"):
        crawl_due_sources(source_ids=source_ids)
    dispatch.assert_not_called()


def test_command_only_passes_approved_enabled_active_real_sources(source_factory, monkeypatch):
    approved = source_factory("approved", approved=True)
    source_factory("legacy")
    source_factory("disabled", enabled=False, approved=True)
    source_factory("inactive", active=False, approved=True)
    source_factory("demo", demo=True, approved=True)
    SiteSuggestion.objects.create(
        name="Pending",
        url="https://pending.ir/",
        origin="https://pending.ir",
        domain_key="pending.ir",
    )
    SiteSuggestion.objects.create(
        name="Rejected",
        url="https://rejected.ir/",
        origin="https://rejected.ir",
        domain_key="rejected.ir",
        status="rejected",
        reviewed_at=timezone.now(),
        review_note="Rejected",
    )
    schedule = Mock(return_value={"scheduled": [approved.pk], "matching_scheduled": []})
    monkeypatch.setattr(f"{COMMAND_MODULE}.crawl_due_sources", schedule)
    output = StringIO()
    call_command("run_site_crawls", "--once", stdout=output)
    schedule.assert_called_once_with(source_ids=[approved.pk])
    result = json.loads(output.getvalue())
    assert result["eligible_sources"] == 1
    assert result["scheduled"] == [approved.pk]


def test_command_empty_approved_queue_stays_empty_even_with_due_legacy(source_factory, monkeypatch):
    source_factory("legacy")
    dispatch = Mock()
    monkeypatch.setattr("ingestion.tasks.crawl_source_task.delay", dispatch)
    output = StringIO()
    call_command("run_site_crawls", "--once", stdout=output)
    result = json.loads(output.getvalue())
    assert result["eligible_sources"] == 0 and result["scheduled"] == []
    dispatch.assert_not_called()


def test_all_configured_includes_legacy_and_approved_without_discovery(source_factory, monkeypatch):
    legacy = source_factory("legacy-configured")
    approved = source_factory("approved-configured", approved=True)
    source_factory("disabled-configured", enabled=False, approved=True)
    source_factory("inactive-configured", active=False)
    source_factory("demo-configured", demo=True)
    SiteSuggestion.objects.create(
        name="Waiting",
        url="https://waiting.ir/",
        origin="https://waiting.ir",
        domain_key="waiting.ir",
    )
    SiteSuggestion.objects.create(
        name="Rejected",
        url="https://rejected.ir/",
        origin="https://rejected.ir",
        domain_key="rejected.ir",
        status="rejected",
        reviewed_at=timezone.now(),
        review_note="Rejected",
    )
    dispatch = Mock()
    monkeypatch.setattr("ingestion.tasks.crawl_source_task.delay", dispatch)
    output = StringIO()
    call_command("run_site_crawls", "--all-configured", "--once", stdout=output)
    result = json.loads(output.getvalue())
    assert result["scope"] == "all_configured"
    assert result["eligible_sources"] == 2
    assert result["scheduled"] == [legacy.pk, approved.pk]
    assert [item.args[0] for item in dispatch.call_args_list] == [legacy.pk, approved.pk]


def test_all_configured_recovers_legacy_matching_backlog(source_factory, monkeypatch):
    legacy = source_factory("legacy-backlog", due=False)
    unmatched(legacy)
    matching = Mock(return_value=[1])
    dispatch = Mock()
    monkeypatch.setattr("ingestion.tasks._dispatch_pending_matching", matching)
    monkeypatch.setattr("ingestion.tasks.crawl_source_task.delay", dispatch)
    output = StringIO()
    call_command("run_site_crawls", "--all-configured", "--once", stdout=output)
    assert json.loads(output.getvalue())["matching_scheduled"] == [legacy.pk]
    matching.assert_called_once_with(legacy.pk)
    dispatch.assert_not_called()


def test_all_configured_empty_scope_stays_empty(monkeypatch):
    schedule = Mock(return_value={"scheduled": [], "matching_scheduled": []})
    monkeypatch.setattr(f"{COMMAND_MODULE}.crawl_due_sources", schedule)
    output = StringIO()
    call_command("run_site_crawls", "--all-configured", "--once", stdout=output)
    schedule.assert_called_once_with(source_ids=[])
    assert json.loads(output.getvalue())["eligible_sources"] == 0


def test_once_reports_failure_without_connection_details(monkeypatch):
    schedule = Mock(side_effect=RuntimeError("password=SECRET retailer/body"))
    monkeypatch.setattr(f"{COMMAND_MODULE}.crawl_due_sources", schedule)
    error_output = StringIO()
    with pytest.raises(CommandError, match="RuntimeError") as error:
        call_command("run_site_crawls", "--once", stderr=error_output)
    assert "SECRET" not in error_output.getvalue() + str(error.value)
    assert json.loads(error_output.getvalue())["error_type"] == "RuntimeError"


@pytest.mark.parametrize("poll", [0, 4, 3601])
def test_poll_interval_is_bounded(poll, monkeypatch):
    schedule = Mock()
    monkeypatch.setattr(f"{COMMAND_MODULE}.crawl_due_sources", schedule)
    with pytest.raises(CommandError, match="between 5 and 3600"):
        call_command("run_site_crawls", "--once", poll_seconds=poll)
    schedule.assert_not_called()


def test_loop_retries_after_failure_and_stops_cleanly(monkeypatch):
    schedule = Mock(
        side_effect=[RuntimeError("private detail"), {"scheduled": [], "matching_scheduled": []}]
    )
    pause = Mock(side_effect=[None, KeyboardInterrupt])
    monkeypatch.setattr(f"{COMMAND_MODULE}.crawl_due_sources", schedule)
    monkeypatch.setattr(f"{COMMAND_MODULE}.time.sleep", pause)
    output, errors = StringIO(), StringIO()
    call_command("run_site_crawls", poll_seconds=5, stdout=output, stderr=errors)
    assert schedule.call_count == 2
    assert pause.call_args_list == [call(5), call(5)]
    assert "private detail" not in errors.getvalue()
    assert "Approved-site crawler stopped." in output.getvalue()


def test_loop_reloads_new_approvals_and_default_poll_interval(source_factory, monkeypatch):
    schedule = Mock(return_value={"scheduled": [], "matching_scheduled": []})
    monkeypatch.setattr(f"{COMMAND_MODULE}.crawl_due_sources", schedule)
    pauses = []

    def pause(seconds):
        pauses.append(seconds)
        if len(pauses) == 1:
            source_factory("newly-approved", approved=True)
            return
        raise KeyboardInterrupt

    monkeypatch.setattr(f"{COMMAND_MODULE}.time.sleep", pause)
    call_command("run_site_crawls", stdout=StringIO())
    assert schedule.call_args_list == [
        call(source_ids=[]),
        call(source_ids=[Source.objects.get(key="newly-approved").pk]),
    ]
    assert pauses == [60, 60]
