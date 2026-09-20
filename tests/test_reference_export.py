"""Reference packet output must not mutate data or execute retailer text."""

import hashlib
import json

import pytest
from django.db import InternalError, OperationalError, connection

from catalog.models import Store
from matching.reference_report import render_reference_html
from scripts import prepare_reference_review as exporter


def _transaction_state():
    with connection.cursor() as cursor:
        if connection.vendor == "sqlite":
            cursor.execute("PRAGMA query_only")
            return connection.transaction_mode, cursor.fetchone()[0]
        cursor.execute("SHOW transaction_isolation")
        isolation = cursor.fetchone()[0]
        cursor.execute("SHOW transaction_read_only")
        return isolation, cursor.fetchone()[0]


@pytest.fixture
def report():
    return {
        "schema_version": 1,
        "label": "Synthetic packet <script>alert(1)</script>",
        "generated_at": "2026-09-19T00:00:00Z",
        "counts": {"approved_count": 0},
        "warnings": ["Machine review only"],
        "cases": [
            {
                "id": "C01",
                "kind": "candidate",
                "reason": "Synthetic evidence",
                "assessment": "insufficient_evidence",
                "blockers": ["package:missing"],
                "pages": [
                    {"id": 1, "url": "javascript:alert(2)"},
                    {"id": 2, "url": "https://retailer.example/product/2"},
                ],
                "variants": [
                    {
                        "id": 3,
                        "title": "<img src=x onerror=alert(3)>",
                        "tasks": [{"id": 7}, {"id": '7" onclick=alert(4)'}],
                        "fields": [{"raw": "</pre><script>alert(5)</script>"}],
                    }
                ],
                "pairs": [],
            }
        ],
    }


def test_report_escapes_every_source_field_and_only_links_valid_http_urls(report):
    rendered = render_reference_html(report)
    assert "<script>" not in rendered and "<img " not in rendered
    assert "&lt;script&gt;" in rendered
    assert 'href="javascript:' not in rendered
    assert 'href="https://retailer.example/product/2"' in rendered
    assert rendered.count('href="http://127.0.0.1:8000/operations/review/') == 1
    assert "تأیید انسانی یا برچسب آموزشی محسوب نمی‌شود" in rendered


@pytest.mark.django_db(transaction=True)
def test_export_preserves_query_only_and_hashes_without_overwriting(tmp_path, monkeypatch, report):
    monkeypatch.setattr(exporter, "ROOT", tmp_path)
    sqlite = connection.vendor == "sqlite"

    def checked_builder(plan):
        expected_state = ("DEFERRED", 1) if sqlite else ("repeatable read", "on")
        assert _transaction_state() == expected_state
        return report

    monkeypatch.setattr(exporter, "build_reference_report", checked_builder)
    plan = tmp_path / "plan.json"
    plan.write_text('{"synthetic":true}', encoding="utf-8")
    output = tmp_path / "data/reference-review/case"
    original_state = _transaction_state()
    if sqlite:
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA query_only = ON")
    try:
        destination, _ = exporter.export_reference_review(plan, output)
        expected_state = (original_state[0], 1) if sqlite else original_state
        assert _transaction_state() == expected_state
    finally:
        if sqlite:
            with connection.cursor() as cursor:
                cursor.execute(f"PRAGMA query_only = {original_state[1]}")
    assert _transaction_state() == original_state
    hashes = json.loads((destination / "checksums.json").read_text())
    for filename, digest in hashes.items():
        assert hashlib.sha256((destination / filename).read_bytes()).hexdigest() == digest
    original = (destination / "report.json").read_bytes()
    with pytest.raises(ValueError, match="already exists"):
        exporter.export_reference_review(plan, output)
    assert (destination / "report.json").read_bytes() == original


@pytest.mark.django_db(transaction=True)
def test_export_blocks_accidental_database_write_and_leaves_no_success_packet(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(exporter, "ROOT", tmp_path)

    def unsafe_builder(plan):
        Store.objects.create(slug="should-not-exist", name="Synthetic write")

    monkeypatch.setattr(exporter, "build_reference_report", unsafe_builder)
    plan = tmp_path / "plan.json"
    plan.write_text("{}", encoding="utf-8")
    output = tmp_path / "data/reference-review/failed"
    original_state = _transaction_state()
    error_type = OperationalError if connection.vendor == "sqlite" else InternalError
    with pytest.raises(error_type, match="read.?only"):
        exporter.export_reference_review(plan, output)
    assert not Store.objects.filter(slug="should-not-exist").exists()
    assert not output.exists()
    assert _transaction_state() == original_state


def test_export_rejects_output_outside_report_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(exporter, "ROOT", tmp_path)
    plan = tmp_path / "plan.json"
    plan.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="below data/reference-review"):
        exporter.export_reference_review(plan, tmp_path / "elsewhere")
    assert not (tmp_path / "elsewhere").exists()
