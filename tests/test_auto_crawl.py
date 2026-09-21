import json
from io import StringIO
from unittest.mock import Mock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from ingestion.management.commands import auto_crawl


@pytest.fixture
def automatic_loop(monkeypatch):
    discovery = Mock(return_value={"status": "skipped"})
    crawl = Mock(return_value=[])
    health = Mock(return_value={"status": "ok", "alert_count": 0, "issues": [], "sources": []})
    monkeypatch.setattr(auto_crawl, "discover_merchants", discovery)
    monkeypatch.setattr(auto_crawl, "crawl_due_sources", crawl)
    monkeypatch.setattr(auto_crawl, "crawl_health", health)
    monkeypatch.setattr(
        auto_crawl.time, "sleep", Mock(side_effect=AssertionError("Unexpected sleep"))
    )
    return discovery, crawl, health


@pytest.mark.parametrize("warning", [False, True])
def test_auto_crawl_logs_concise_health_after_crawling(automatic_loop, warning):
    _, crawl, health = automatic_loop
    health.return_value = {
        "status": "warning" if warning else "ok",
        "alert_count": int(warning),
        "issues": [],
        "sources": [
            {"source": "healthy-source", "issues": [], "private": "must-not-log"},
            {
                "source": "affected-source",
                "issues": [{"code": "crawl_failed", "message": "long details"}] if warning else [],
            },
        ],
    }
    events = []
    crawl.side_effect = lambda: events.append("crawl") or []
    health.side_effect = lambda: events.append("health") or health.return_value
    stdout = StringIO()
    call_command("auto_crawl", once=True, stdout=stdout)
    assert events == ["crawl", "health"]
    report = json.loads(stdout.getvalue().splitlines()[-1])
    assert report == {
        "event": "crawl_health",
        "status": "warning" if warning else "ok",
        "alert_count": int(warning),
        "issues": [],
        "sources": [{"source": "affected-source", "issues": ["crawl_failed"]}] if warning else [],
    }
    assert "must-not-log" not in stdout.getvalue() and "long details" not in stdout.getvalue()


def test_health_error_does_not_terminate_successful_once_cycle(automatic_loop):
    _, crawl, health = automatic_loop
    health.side_effect = RuntimeError("private database connection details")
    stdout = StringIO()
    call_command("auto_crawl", once=True, stdout=stdout)
    crawl.assert_called_once()
    assert json.loads(stdout.getvalue().splitlines()[-1]) == {
        "event": "crawl_health",
        "status": "unavailable",
        "error_type": "RuntimeError",
    }
    assert "private database" not in stdout.getvalue()


def test_health_error_cannot_mask_original_crawl_failure(automatic_loop):
    _, crawl, health = automatic_loop
    crawl.side_effect = RuntimeError("original crawl failure")
    health.side_effect = ValueError("secondary health failure")
    stdout, stderr = StringIO(), StringIO()
    with pytest.raises(CommandError, match="original crawl failure"):
        call_command("auto_crawl", once=True, stdout=stdout, stderr=stderr)
    health.assert_called_once()
    assert "original crawl failure" in stderr.getvalue()
    assert json.loads(stdout.getvalue().splitlines()[-1])["status"] == "unavailable"


def test_discover_only_does_not_crawl_or_report_unrelated_health(automatic_loop):
    discovery, crawl, health = automatic_loop
    call_command("auto_crawl", discover_only=True, stdout=StringIO())
    discovery.assert_called_once()
    crawl.assert_not_called()
    health.assert_not_called()


def test_discovery_exception_does_not_skip_existing_sources(automatic_loop):
    discovery, crawl, health = automatic_loop
    discovery.side_effect = RuntimeError("private discovery failure details")
    stdout = StringIO()
    with pytest.raises(CommandError, match="Discovery failed"):
        call_command("auto_crawl", once=True, stdout=stdout)
    crawl.assert_called_once()
    health.assert_called_once()
    assert json.loads(stdout.getvalue().splitlines()[0]) == {
        "status": "failed",
        "error_type": "RuntimeError",
    }
    assert "private discovery" not in stdout.getvalue()


def test_discovery_exception_does_not_terminate_continuous_loop(automatic_loop, monkeypatch):
    discovery, crawl, health = automatic_loop
    discovery.side_effect = [RuntimeError("discovery failed"), {"status": "skipped"}]
    monkeypatch.setattr(auto_crawl.time, "sleep", Mock(side_effect=[None, KeyboardInterrupt()]))
    call_command("auto_crawl", stdout=StringIO())
    assert discovery.call_count == crawl.call_count == health.call_count == 2
