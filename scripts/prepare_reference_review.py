"""Export an explicit reference-review plan without changing catalog or labels.

The JSON plan names exact page IDs and why each candidate/control was selected.
Reports stay under data/reference-review; no downloaded evidence belongs in Git.
"""

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.db import connection, transaction  # noqa: E402

from matching.reference import build_reference_report  # noqa: E402
from matching.reference_report import render_reference_html  # noqa: E402


def export_reference_review(plan_path, output=None):
    plan_bytes = Path(plan_path).read_bytes()
    plan = json.loads(plan_bytes.decode("utf-8"))
    base = (ROOT / "data/reference-review").resolve()
    destination = (
        Path(output).resolve()
        if output
        else base / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    )
    if not destination.is_relative_to(base) or destination == base:
        raise ValueError("Output must be a new directory below data/reference-review")
    if destination.exists():
        raise ValueError("Output already exists; reports are never overwritten")

    # Capture a coherent database view and forbid writes for the export. SQLite's
    # development default IMMEDIATE transaction must not claim the writer lock.
    sqlite = connection.vendor == "sqlite"
    old_mode = getattr(connection, "transaction_mode", None)
    old_query_only = 0
    if sqlite:
        connection.ensure_connection()
        connection.transaction_mode = "DEFERRED"
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA query_only")
            old_query_only = int(cursor.fetchone()[0])
            cursor.execute("PRAGMA query_only = ON")
    try:
        with transaction.atomic():
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            report = build_reference_report(plan)
    finally:
        if sqlite:
            with connection.cursor() as cursor:
                cursor.execute(f"PRAGMA query_only = {old_query_only}")
            connection.transaction_mode = old_mode
    report["plan_sha256"] = hashlib.sha256(plan_bytes).hexdigest()
    encoded = json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8")
    html = render_reference_html(report)
    destination.mkdir(parents=True, exist_ok=False)
    (destination / "plan.json").write_bytes(plan_bytes)
    (destination / "report.json").write_bytes(encoded)
    (destination / "review.html").write_bytes(html.encode("utf-8"))
    (destination / "checksums.json").write_text(
        json.dumps(
            {
                "plan.json": report["plan_sha256"],
                "report.json": hashlib.sha256(encoded).hexdigest(),
                "review.html": hashlib.sha256(html.encode("utf-8")).hexdigest(),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return destination, report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        destination, report = export_reference_review(args.plan, args.output)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Reference review export failed: {error}\n")
    print(
        json.dumps({"directory": str(destination), "counts": report["counts"]}, ensure_ascii=False)
    )


if __name__ == "__main__":
    main()
