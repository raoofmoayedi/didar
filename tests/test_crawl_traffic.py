import gzip
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from email.message import Message
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ingestion import traffic
from ingestion.http import CrawlError, SafeHTTPClient


@pytest.fixture
def budget(settings, tmp_path):
    settings.DATA_DIR = tmp_path
    settings.CRAWL_TRAFFIC_DAILY_MIB = 1
    settings.CRAWL_TRAFFIC_MONTHLY_MIB = 2
    return tmp_path


def test_shared_reservations_cannot_exceed_daily_budget(budget):
    def reserve():
        try:
            return traffic.reserve_request(700_000)
        except traffic.TrafficLimitReached:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        tickets = list(pool.map(lambda _: reserve(), range(2)))
    accepted = [ticket for ticket in tickets if ticket is not None]
    assert len(accepted) == 1
    traffic.record_completed_response(accepted[0], 1000)
    assert reserve() is not None
    usage = next(item for key, item in traffic.traffic_status().items() if key.startswith("day:"))
    assert usage["completed_body_bytes"] == 1000
    assert usage["requests"] == 2
    assert usage["charged_bytes"] <= usage["limit_bytes"]


def test_monthly_budget_remains_after_new_day(budget, settings, monkeypatch):
    settings.CRAWL_TRAFFIC_MONTHLY_MIB = 1
    monkeypatch.setattr(traffic.timezone, "localdate", lambda: date(2026, 12, 1))
    traffic.reserve_request(700_000)
    # An incomplete request keeps its reservation.
    monkeypatch.setattr(traffic.timezone, "localdate", lambda: date(2026, 12, 2))
    with pytest.raises(traffic.TrafficLimitReached):
        traffic.reserve_request(700_000)
    monkeypatch.setattr(traffic.timezone, "localdate", lambda: date(2027, 1, 1))
    assert traffic.reserve_request(700_000)


def source():
    return SimpleNamespace(
        base_url="https://shop.example",
        config={"max_response_bytes": 1024, "retries": 0},
        allow_private_hosts=False,
    )


def test_pause_refuses_network_before_dns(budget, settings, monkeypatch):
    settings.CRAWL_TRAFFIC_DAILY_MIB = 0
    dns = MagicMock(side_effect=AssertionError("Network call while paused"))
    monkeypatch.setattr("ingestion.http.socket.getaddrinfo", dns)
    assert not traffic.traffic_available()
    with pytest.raises(CrawlError, match="budget"):
        SafeHTTPClient(source()).get("https://shop.example/product")
    dns.assert_not_called()


@pytest.mark.parametrize("separate_wire_limit", [False, True])
def test_gzip_counts_wire_body_and_preserves_decoding(budget, monkeypatch, separate_wire_limit):
    payload = b"<html>" + b"p" * (4000 if separate_wire_limit else 500) + b"</html>"
    compressed = gzip.compress(payload)
    response = MagicMock(status=200)
    response.headers = Message()
    response.headers["Content-Type"] = "text/html; charset=utf-8"
    response.getheader.side_effect = lambda key, default=None: {
        "Content-Type": "text/html",
        "Content-Encoding": "gzip",
        "Content-Length": str(len(compressed)),
    }.get(key, default)
    response.read1.side_effect = [compressed, b""]
    connection = MagicMock()
    connection.return_value.getresponse.return_value = response
    monkeypatch.setattr("ingestion.http._PinnedHTTPSConnection", connection)
    monkeypatch.setattr(
        "ingestion.http.socket.getaddrinfo",
        lambda *a, **kw: [(None, None, None, None, ("1.1.1.1", 443))],
    )
    retailer = source()
    if separate_wire_limit:
        retailer.config.update(max_response_bytes=8192, max_wire_bytes=1024)
    assert SafeHTTPClient(retailer).get("https://shop.example/product") == payload.decode()
    assert connection.return_value.request.call_args.kwargs["headers"]["Accept-Encoding"] == "gzip"
    usage = next(item for key, item in traffic.traffic_status().items() if key.startswith("day:"))
    assert usage["charged_bytes"] == len(compressed) + traffic.REQUEST_OVERHEAD
    assert usage["completed_body_bytes"] == len(compressed)


def test_retry_charges_each_incomplete_request(budget, monkeypatch):
    retailer = source()
    retailer.config["retries"] = 2
    connection = MagicMock()
    connection.return_value.getresponse.side_effect = TimeoutError("fixture")
    monkeypatch.setattr("ingestion.http._PinnedHTTPSConnection", connection)
    monkeypatch.setattr(
        "ingestion.http.socket.getaddrinfo",
        lambda *a, **kw: [(None, None, None, None, ("1.1.1.1", 443))],
    )
    monkeypatch.setattr("ingestion.http.time.sleep", lambda _: None)
    with pytest.raises(CrawlError, match="3 attempt"):
        SafeHTTPClient(retailer).get("https://shop.example/product")
    usage = next(item for key, item in traffic.traffic_status().items() if key.startswith("day:"))
    assert usage["requests"] == 3
    assert usage["charged_bytes"] == 3 * (traffic.REQUEST_OVERHEAD + 1025)
    assert usage["completed_body_bytes"] == 0


@pytest.mark.django_db
def test_paused_scheduler_skips_new_downloads(budget, settings, monkeypatch):
    from catalog.models import Source, Store
    from ingestion import tasks

    settings.CRAWL_TRAFFIC_DAILY_MIB = 0
    store = Store.objects.create(name="Synthetic retailer", slug="budget-shop")
    retailer = Source.objects.create(
        store=store, key="budget-shop", base_url="https://shop.example"
    )
    download = MagicMock(side_effect=AssertionError("Download while paused"))
    monkeypatch.setattr(tasks, "crawl_source", download)
    monkeypatch.setattr(tasks.crawl_source_task, "delay", download)
    assert tasks.crawl_due_sources()["scheduled"] == []
    assert tasks.crawl_source_task(retailer.pk)["status"] == "traffic_paused"
    retailer.refresh_from_db()
    assert not retailer.crawl_lease_token
    download.assert_not_called()
