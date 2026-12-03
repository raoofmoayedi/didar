"""Fetch current known retailer pages without changing prices or product identity.

The dated HTML archives and manifest are evidence for parser regression review.
This is bounded by known current pages, honors robots, and makes no catalog writes.
"""

import argparse
import gzip
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Semaphore
from urllib.parse import urljoin

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django

django.setup()

from catalog.models import RetailerProductPage  # noqa: E402
from ingestion.discovery import RobotsPolicy  # noqa: E402
from ingestion.http import CrawlError, SafeHTTPClient  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source", action="append", default=[], help="Exact source key; repeatable"
    )
    parser.add_argument("--page-id", action="append", type=int, default=[], help="Known page ID")
    parser.add_argument("--limit", type=int, default=20, help="Maximum known pages (1–1000)")
    args = parser.parse_args()
    if not 1 <= args.limit <= 1000:
        parser.error("--limit must be between 1 and 1000")
    selected = RetailerProductPage.objects.filter(
        source__enabled=True,
        source__store__is_demo=False,
        source__store__is_active=True,
        source__adapter__in=["technolife", "farnaa", "phone-jsonld"],
        variants__is_current=True,
    )
    if args.source:
        selected = selected.filter(source__key__in=args.source)
    if args.page_id:
        selected = selected.filter(pk__in=args.page_id)
    pages = list(selected.select_related("source").distinct().order_by("pk")[: args.limit])
    if not pages:
        parser.error("No current live pages match the selected scope")
    output = Path("data/catalog-audit") / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    output.mkdir(parents=True)
    policies, limits = {}, {}
    for page in pages:
        origin = page.source.base_url
        if origin in policies:
            continue
        limits[origin] = Semaphore(2)
        try:
            client = SafeHTTPClient(page.source)
            client.retries = 0
            policies[origin] = RobotsPolicy(
                client.get(urljoin(origin, "/robots.txt"), content_types=("text/plain",))
            )
        except CrawlError as exc:
            policies[origin] = (
                RobotsPolicy("") if getattr(exc, "status_code", None) in (404, 410) else str(exc)
            )

    def fetch(page):
        result = {"page_id": page.pk, "source_id": page.source_id, "url": page.url}
        try:
            policy = policies[page.source.base_url]
            if isinstance(policy, str):
                raise CrawlError(policy)
            if not policy.allows(page.url):
                raise CrawlError("robots.txt disallows product URL")

            def guard(target):
                if not policy.allows(target):
                    raise CrawlError("robots.txt disallows redirect destination")

            with limits[page.source.base_url]:
                html = SafeHTTPClient(page.source).get(page.url, url_guard=guard)
            result["fetched_at"] = datetime.now(timezone.utc).isoformat()
            with gzip.open(output / f"{page.pk}.html.gz", "wt", encoding="utf-8") as archive:
                archive.write(html)
            result["status"] = "fetched"
        except Exception as exc:
            result.update(status="error", error=str(exc))
        return result

    rows = []
    print(str(output), flush=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        for row in pool.map(fetch, pages):
            rows.append(row)
            with (output / "manifest.jsonl").open("a", encoding="utf-8") as manifest:
                manifest.write(json.dumps(row, ensure_ascii=False) + "\n")
            if len(rows) % 25 == 0:
                print(f"Fetched {len(rows)}/{len(pages)}", flush=True)
    print(
        json.dumps(
            {
                "directory": str(output),
                "pages": len(rows),
                "limit": args.limit,
                "scope": "selected known pages only; not full-store coverage",
                "errors": sum(r["status"] == "error" for r in rows),
            }
        )
    )
    if any(row["status"] == "error" for row in rows):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
