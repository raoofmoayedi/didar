# Source ingestion

Sources are administrator-configured database records. No live retailer is
enabled by default, and the adapters do not pretend that demo prices are live.

`python manage.py crawl --source atlas-demo --dry-run` validates a configured
source without changing any database model. Remove `--dry-run` to save page
snapshots, variants, offers and observations. Replace `atlas-demo` with the
actual source key. A partial or failed crawl exits nonzero and saves the error in
`CrawlRun`; failed pages leave existing prices untouched.

## Inline/import adapter

Set `Source.adapter` to `inline` or `import`, set its `base_url` to the store
origin, and provide records in `Source.config`:

```json
{
  "records": [{
    "external_id": "product-24",
    "url": "https://merchant.example/products/24",
    "title": "Samsung Galaxy S24 256 GB",
    "category": "phone",
    "brand": "Samsung",
    "model": "Galaxy S24",
    "attributes": {"storage_gb": 256, "ram_gb": 8, "package": "standard"},
    "variants": [{
      "external_id": "sku-24-black",
      "color": "black",
      "price": "۵۰٬۰۰۰٬۰۰۰",
      "currency": "IRT",
      "price_kind": "cash",
      "availability": "in_stock",
      "condition": "new",
      "registration": "registered"
    }]
  }]
}
```

Each physical/technical variant needs a stable source identifier. Currency must
be explicit: `IRT` means toman and `IRR` means rial. Decimal conversion rejects
fractional toman instead of rounding. Missing, installment and negotiable prices
never become comparable cash prices. Original input is retained in snapshots.
Missing condition remains `unknown`. Missing registration remains `unknown`
for phones and cellular/unspecified tablets; only an explicitly WiFi tablet
gets `not_applicable` automatically.

## JSON-LD adapter

Set `Source.adapter` to `jsonld` and `base_url` to the actual merchant origin:

```json
{
  "urls": ["https://merchant.example/products/24"],
  "defaults": {"category": "phone", "currency": "IRR"},
  "attribute_map": {"Storage": "storage_gb", "Memory": "ram_gb"},
  "timeout_seconds": 10,
  "max_response_bytes": 2097152,
  "retries": 2
}
```

Each URL can also be an object with `url`, `category`, `brand`, `model` and
`attributes` overrides. The parser reads Product, ProductGroup, hasVariant,
Offer and graph references. It does not guess technical identity from titles.
AggregateOffer range boundaries are not treated as confirmed offers. Stores
without usable JSON-LD need a dedicated adapter, not fabricated fallback data.

`jsonld-2` uses stable offer identifiers even for a currently single-offer SKU,
and namespaces configured page IDs by intrinsic product identity. After a fully
successful recrawl, superseded legacy `jsonld-1` variants from visited page URLs
are retired; history and human decisions remain on the original versions.
Partial runs, dry-run, unvisited pages and concurrently refreshed evidence do
not authorize retirement. The run coverage records retired IDs.

Explicit URLs or bounded discovery can supply product pages. Scheme, hostname and port must match the
source origin, including redirects. All resolved addresses are checked and the
actual HTTP socket connects to a checked address; TLS still validates the source
hostname. Private/loopback/link-local addresses require the explicit
`Source.allow_private_hosts` setting. Ambient proxies and URL credentials are
not used. Responses, request time and retry counts have enforced limits.

## Catalog and sitemap discovery

Use `config.discovery` instead of, or alongside, `urls`. This example is a
configuration template, not a connected or verified real store:

```json
{
  "defaults": {"currency": "IRR"},
  "attribute_map": {"Storage": "storage_gb", "Memory": "ram_gb"},
  "discovery": {
    "catalogs": [
      {"url": "https://merchant.example/phones", "category": "phone"},
      {"url": "https://merchant.example/televisions", "category": "television"}
    ],
    "product_selector": "a.product-link",
    "next_selector": "a[rel=next]",
    "sitemaps": [
      {"url": "https://merchant.example/phones-sitemap.xml", "category": "phone"}
    ],
    "product_url_patterns": ["/products/*"],
    "max_pages": 100,
    "max_products": 500
  }
}
```

Selectors and category mapping must be verified against the target merchant.
Discovery follows catalog pagination and nested sitemap indexes, deduplicates
URLs and prevents cycles. Query strings are preserved; fragments are removed.
Robots policy is checked before discovery/product requests and redirect targets.
An unavailable policy (except 404/410), invalid selectors, broken pages,
conflicting metadata or exhausted budgets cannot become a complete run.
Discovery is same-origin and XML DTD/entity declarations are rejected.

`CrawlRun.coverage` and the operations page distinguish completion of the
**configured scope** from an entire store catalog. Reaching a configured cap is
conservatively reported as truncated, even if the catalog happens to end there.
Limits: 1–1000 discovery pages and 1–5000 combined product URLs, at most 500
of which may be explicitly listed. Network responses remain byte/time bounded. Missing
links, lazy-loaded JavaScript listings, compressed sitemap files and store-only
APIs need a dedicated adapter. No percentage of an unknown store catalog is
invented. Plain explicit-URL mode does not retrieve robots.txt automatically;
discovery mode does, including for additional explicit URLs.

`python manage.py crawl_status` reports configured sources and last persisted
coverage without network calls. `python manage.py crawl --dry-run` checks all
enabled sources without writing data. The shipped sources are three inline
demo catalogs of 20 records each; they are not live retailer crawls.

## Extension and persistence

Subclass `ingestion.crawlers.BaseStoreCrawler`, implement `records()`, and register
the class with `CrawlerRegistry.register(name, crawler_class)` during application
startup. A crawler returns ordinary records and records per-page failures in
`self.errors`; it never changes catalog or matching models directly.
It also sets `self.coverage["complete_within_configured_scope"]` after finishing
its documented scope; the conservative default is incomplete.

`ingest_record` is atomic per record. Price and condition changes preserve
human-approved matching. Reusing a page/variant identifier for a different
technical identity closes the old revision and creates a fresh unmatched one;
the old product and price history stay attached to their original revision.
An observation is append-only through this service. Repeated identical states
refresh `last_seen_at` without duplicating observations; pass explicit aware
`observed_at` values when importing a time series. Replaying the same timestamp
and payload is idempotent. `ingest_record`, `crawl_source` and the crawl command
do not invoke matching or an LLM. Crawl summaries include `variant_ids` and
`new_variant_ids`; dry-run previews have no database IDs.

`ingestion.tasks.crawl_due_sources` is the Celery beat entry point. It claims due
enabled sources before dispatch, and workers persist failure state before
raising an error. After persistence, the scheduled worker separately enqueues
matching for current unmatched variants belonging to that source, including
backlog left by earlier failed delivery. Beat also recovers pending matching
independently of the next crawl time. This happens through
`transaction.on_commit`; it never occurs for dry-run. The root project configures
the beat interval and broker.

Workers own an expiring source lease; stale deliveries cannot persist records
or replace a newer worker's schedule. Failed/partial crawls retry with bounded
backoff. Real Redis/PostgreSQL worker behavior still needs validation in the
deployment environment; local tests cover eager tasks, dispatch failure,
recovery, and lease fencing.
