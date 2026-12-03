"""Preview or apply a dated snapshot_catalog archive with original fetch times.

No network is used. Historical evidence is not edited. Changed identities create
new source revisions through ingest_record, and strict matching leaves ambiguity
in the review queue. Always inspect preview.json before using --apply.
"""

import argparse
import gzip
import json
import os
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django

django.setup()

from django.db import transaction  # noqa: E402

from catalog.models import RetailerProductPage  # noqa: E402
from ingestion.crawlers import CrawlerRegistry  # noqa: E402
from ingestion.services import ingest_record  # noqa: E402
from matching.features import missing  # noqa: E402
from matching.services import match_variant  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    results = []
    for line in (args.directory / "manifest.jsonl").read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if row["status"] != "fetched":
            continue
        result = {"page_id": row["page_id"]}
        try:
            page = RetailerProductPage.objects.select_related("source__store").get(pk=row["page_id"])
            source = page.source
            if not source.enabled or source.store.is_demo or not source.store.is_active:
                raise ValueError("Source is not an enabled live merchant")
            if page.url != row["url"] or source.pk != row["source_id"]:
                raise ValueError("Source page changed since snapshot")
            with gzip.open(args.directory / f"{page.pk}.html.gz", "rt", encoding="utf-8") as f:
                html = f.read()
            records = list(
                CrawlerRegistry.get(source.adapter)(source).parse_html(
                    html,
                    page.url,
                    source.config.get("defaults", {}),
                    source.config.get("attribute_map", {}),
                )
            )
            if len(records) != 1:
                raise ValueError("Expected exactly one source product record")
            record = records[0]
            if str(record["external_id"]) != page.external_id:
                raise ValueError("Parser changed the page identifier")
            observed_at = datetime.fromisoformat(row["fetched_at"])
            variants = ingest_record(source, record, observed_at=observed_at, dry_run=True)
            previous = {v.external_id: v for v in page.variants.filter(is_current=True)}
            result.update(
                variants=len(variants),
                previous_variants=len(previous),
                previous_complete=sum(not missing(v) for v in previous.values()),
                revised=sum(
                    v.external_id in previous
                    and v.identity_hash != previous[v.external_id].identity_hash
                    for v in variants
                ),
                complete=sum(not missing(v) for v in variants),
                missing_counts=dict(Counter(key for v in variants for key in missing(v))),
                field_statuses={
                    key: field["status"]
                    for key, field in record.get("_retailer_evidence", {})
                    .get("field_evidence", {})
                    .items()
                },
                offer_conditions=dict(Counter(v.preview_offer["condition"] for v in variants)),
                price_kinds=dict(Counter(v.preview_offer["price_kind"] for v in variants)),
                parser_version=record.get("_parser_version"),
                conflicts=record.get("attributes", {}).get("identity_conflicts", []),
                previously_published=sorted(
                    {v.product_id for v in previous.values() if v.product_id}
                ),
            )
            if args.apply:
                with transaction.atomic():
                    imported = ingest_record(source, record, observed_at=observed_at)
                    for variant in imported:
                        if not variant.human_verified and not variant.product_id:
                            match_variant(variant, use_llm=False)
                    result["published_after"] = list(
                        page.variants.filter(is_current=True, product_id__isnull=False)
                        .values_list("product_id", flat=True)
                        .distinct()
                    )
            result["status"] = "applied" if args.apply else "validated"
        except Exception as exc:
            result.update(status="error", error=str(exc))
        results.append(result)
        if len(results) % 50 == 0:
            print(f"{'Applied' if args.apply else 'Validated'} {len(results)} pages", flush=True)
    output = args.directory / ("applied.json" if args.apply else "preview.json")
    report = {
        "pages": len(results),
        "errors": [r for r in results if r["status"] == "error"],
        "revised_variants": sum(r.get("revised", 0) for r in results),
        "source_conflicts": [r for r in results if r.get("conflicts")],
        "results": results,
    }
    output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "results"}))
    if report["errors"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
