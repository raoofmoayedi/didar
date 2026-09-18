"""The bounded audit command must never mutate catalog data or hide network failures."""

import json
import sys

import pytest

from catalog.models import Category, PageSnapshot, Source, Store
from ingestion.http import CrawlError
from ingestion.services import ingest_record
from scripts import snapshot_catalog


@pytest.mark.django_db
@pytest.mark.parametrize("network_error", [False, True])
def test_selected_snapshot_is_read_only_and_network_failures_are_reported(
    monkeypatch, tmp_path, network_error
):
    Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(slug="audit", name="Audit", is_demo=False)
    source = Source.objects.create(
        key="audit", store=store, adapter="phone-jsonld", base_url="https://fixture.example"
    )
    pages = []
    for number in range(2):
        variant = ingest_record(
            source,
            {
                "external_id": str(number),
                "url": f"https://fixture.example/{number}",
                "title": "Synthetic phone",
                "category": "phone",
                "brand": "Example",
                "model": "Alpha",
                "variants": [{"external_id": "offer", "price": None}],
            },
        )[0]
        pages.append(variant.page)
    before = PageSnapshot.objects.count()
    requested = []

    class Client:
        def __init__(self, source):
            pass

        def get(self, url, **kwargs):
            requested.append(url)
            if network_error:
                # Network errors do not necessarily carry an HTTP status code.
                raise CrawlError("connection unavailable")
            return "User-agent: *\nAllow: /" if url.endswith("robots.txt") else "<html></html>"

    monkeypatch.setattr(snapshot_catalog, "SafeHTTPClient", Client)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys, "argv", ["snapshot_catalog", "--page-id", str(pages[1].pk), "--limit", "1"]
    )
    if network_error:
        with pytest.raises(SystemExit, match="1"):
            snapshot_catalog.main()
    else:
        snapshot_catalog.main()
    manifest = next(tmp_path.glob("data/catalog-audit/*/manifest.jsonl"))
    rows = [json.loads(line) for line in manifest.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1 and rows[0]["page_id"] == pages[1].pk
    assert rows[0]["status"] == ("error" if network_error else "fetched")
    assert pages[0].url not in requested
    assert PageSnapshot.objects.count() == before
    for page in pages:
        observed_at = page.last_seen_at
        page.refresh_from_db()
        assert page.last_seen_at == observed_at


@pytest.mark.parametrize("limit", ["0", "1001"])
def test_invalid_audit_bound_rejected_before_database_or_network(monkeypatch, limit):
    monkeypatch.setattr(sys, "argv", ["snapshot_catalog", "--limit", limit])
    with pytest.raises(SystemExit, match="2"):
        snapshot_catalog.main()
