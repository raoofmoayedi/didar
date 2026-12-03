"""Read-only comparison of published offers with fresh, robots-allowed retailer pages.

Run from the project root. Evidence (HTML + parsed records + differences) stays
under data/price-audit; no catalog rows are modified by this script.
"""

import argparse
import gzip
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django

django.setup()

from bs4 import BeautifulSoup  # noqa: E402

from catalog.models import Offer, RetailerProductPage  # noqa: E402
from ingestion.discovery import RobotsPolicy  # noqa: E402
from ingestion.http import CrawlError, SafeHTTPClient  # noqa: E402
from ingestion.money import price_terms  # noqa: E402
from ingestion.retailers import FarnaaCrawler, TechnolifeCrawler  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--category")
    args = parser.parse_args()
    output = Path("data/price-audit") / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    output.mkdir(parents=True)
    pages = RetailerProductPage.objects.filter(
        source__enabled=True,
        source__store__is_demo=False,
        variants__is_current=True,
        variants__product__is_active=True,
        variants__product__is_demo=False,
    )
    if args.category:
        pages = pages.filter(variants__category__slug=args.category)
    pages = list(pages.select_related("source").distinct().order_by("pk"))
    policies = {}
    for page in pages:
        origin = page.source.base_url
        if origin in policies:
            continue
        try:
            robots = SafeHTTPClient(page.source).get(
                urljoin(origin, "/robots.txt"), content_types=("text/plain",)
            )
            policies[origin] = RobotsPolicy(robots)
        except CrawlError as exc:
            policies[origin] = RobotsPolicy("") if exc.status_code in (404, 410) else str(exc)

    # Snapshot the published values before the network phase; worker threads do not use ORM.
    published = {}
    for offer in Offer.objects.filter(
        variant__page_id__in=[p.pk for p in pages],
        variant__is_current=True,
    ).select_related("variant"):
        published.setdefault(offer.variant.page_id, {})[offer.variant.external_id] = {
            "price": offer.price_toman,
            "availability": offer.availability,
            "seller": offer.merchant_name,
        }

    def audit(page):
        result = {"page_id": page.pk, "source_id": page.source_id, "url": page.url}
        try:
            policy = policies[page.source.base_url]
            if isinstance(policy, str):
                raise CrawlError(policy)
            if not policy.allows(page.url):
                raise CrawlError("robots.txt disallows this URL")
            cls = {"technolife": TechnolifeCrawler, "farnaa": FarnaaCrawler}.get(
                page.source.adapter
            )
            if cls is None:
                raise CrawlError("No audited retailer parser for this source")
            html = SafeHTTPClient(page.source).get(page.url)
            result["fetched_at"] = datetime.now(timezone.utc).isoformat()
            with gzip.open(output / f"{page.pk}.html.gz", "wt", encoding="utf-8") as archive:
                archive.write(html)
            category = page.source.config.get("defaults", {}).get("category")
            record = next(cls(page.source).parse_html(html, page.url, {"category": category}))
            result["record"] = record
            fresh = {
                str(item["external_id"]): {
                    "price": price_terms(item.get("price"), item["currency"])[0],
                    "availability": item["availability"],
                    "seller": item.get("marketplace_seller") or "",
                }
                for item in record["variants"]
            }
            old = published.get(page.pk, {})
            result["differences"] = [
                {"variant": key, "before": old.get(key), "now": fresh.get(key)}
                for key in sorted(set(old) | set(fresh))
                if old.get(key) != fresh.get(key)
            ]
            # Independent rendered-page evidence for manual currency/discount checks.
            soup = BeautifulSoup(html, "html.parser")
            for node in soup(["script", "style", "nav", "footer"]):
                node.decompose()
            text = soup.get_text(" ", strip=True)
            result["rendered_toman_prices"] = sorted(
                {
                    value["price"]
                    for value in fresh.values()
                    if value["price"] and f"{value['price']:,}" in text
                }
            )
            result["status"] = "checked"
        except Exception as exc:
            result.update(status="error", error=str(exc))
        return result

    rows = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        for row in pool.map(audit, pages):
            rows.append(row)
            print(
                json.dumps(
                    {
                        key: value
                        for key, value in row.items()
                        if key
                        not in {
                            "record",
                            "differences",
                            "rendered_toman_prices",
                        }
                    }
                    | {"differences": len(row.get("differences", []))},
                    ensure_ascii=False,
                ),
                flush=True,
            )
    report = {
        "pages": len(rows),
        "checked": sum(r["status"] == "checked" for r in rows),
        "changed_pages": sum(bool(r.get("differences")) for r in rows),
        "rows": rows,
    }
    (output / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "report": str(output / "report.json"),
                **{k: v for k, v in report.items() if k != "rows"},
            }
        )
    )


if __name__ == "__main__":
    main()
