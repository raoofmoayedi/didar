"""Bounded read-only probes of candidate public retailer endpoints."""

import hashlib
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ingestion.http import SafeHTTPClient  # noqa: E402

URLS = [
    "https://www.technolife.com/robots.txt",
    "https://www.technolife.com/product-99485/",
    "https://farnaa.com/robots.txt",
    "https://farnaa.com/product/43540/mobile/samsung-galaxy-a56-5g-256gb-and-8gb-ram-mobile-phone",
    "https://www.19kala.com/robots.txt",
    "https://www.19kala.com/samsung-galaxy-a56",
]


def probe(url):
    parts = urlsplit(url)
    source = SimpleNamespace(
        base_url=f"{parts.scheme}://{parts.netloc}",
        allow_private_hosts=False,
        config={"timeout_seconds": 15, "max_response_bytes": 10485760, "retries": 0},
    )
    try:
        client = SafeHTTPClient(source)
        content_types = (
            ("text/plain",)
            if parts.path == "/robots.txt"
            else (
                "text/xml",
                "application/xml",
                "application/gzip",
                "application/x-gzip",
                "application/octet-stream",
            )
            if parts.path.endswith((".xml", ".xml.gz"))
            else None
        )
        body = client.get(url, content_types=content_types)
        directory = Path(__file__).resolve().parents[1] / "data/source-probes"
        directory.mkdir(parents=True, exist_ok=True)
        suffix = (
            ".robots.txt"
            if parts.path == "/robots.txt"
            else "."
            + hashlib.sha256(parts.path.encode()).hexdigest()[:10]
            + (".xml" if parts.path.endswith((".xml", ".xml.gz")) else ".html")
        )
        path = directory / (parts.hostname + suffix)
        path.write_text(body, encoding="utf-8")
        soup = BeautifulSoup(
            "" if parts.path.endswith((".xml", ".xml.gz")) else body, "html.parser"
        )
        data = []
        for node in soup.select('script[type="application/ld+json"], script#__NEXT_DATA__'):
            try:
                value = json.loads(node.string or node.get_text())
                data.append(
                    {
                        "id": node.get("id"),
                        "keys": list(value)[:10] if isinstance(value, dict) else "list",
                    }
                )
            except ValueError:
                data.append({"malformed": True})
        return {
            "url": url,
            "final_url": client.last_url,
            "bytes": len(body.encode()),
            "file": str(path),
            "data": data,
            "robots": body[:4000] if parts.path == "/robots.txt" else None,
        }
    except Exception as error:
        return {"url": url, "error": str(error)}


if __name__ == "__main__":
    with ThreadPoolExecutor(max_workers=3) as pool:
        for result in pool.map(probe, sys.argv[1:] or URLS):
            print(json.dumps(result, ensure_ascii=True))
