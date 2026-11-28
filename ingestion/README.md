# Source ingestion

Sources are administrator-configured database records. No live retailer is
enabled by default, and the adapters do not pretend that demo prices are live.

## Site proposals and approval

Visitors can submit a store at `/suggest-site/` without an account. Authorized
staff manage the queue at `/operations/sites/`, add proposals at
`/operations/sites/add/`, and approve or reject an individual proposal. Review
requires an active staff account with `catalog.review_sitesuggestion`; an active
superuser qualifies. Django's `createsuperuser` and `changepassword` commands
provide interactive account/password setup. Do not store credentials in source
files or command arguments.

`ingestion.site_suggestions` normalizes and deduplicates proposals without DNS or
HTTP requests. Public submissions, administrative additions, and automatically
discovered merchants all remain pending until approval. Automatic discovery may
query public search/directory services, but it does not probe a candidate store
or create its `Source` before review. Existing legacy sources are unchanged.

Approval creates a real, active store and enabled source, sets its first crawl
due immediately, and records the reviewer, time and note. It performs no network
request or eager crawl in the web request. The administrator selects one product
page, a catalog with verified CSS selectors, or a sitemap with a product-path
pattern. The approved URL may correct the submitted domain's HTTP/HTTPS scheme
or leading `www`; another domain or unrelated subdomain is rejected. Once
approved, the HTTP client remains strictly bound to that selected origin.

New sources have `allow_private_hosts=False`, `respect_robots=True`, bounded
HTTP responses, and a crawl interval of 15–10080 minutes. The review UI defaults
to 360 minutes, 10 discovery pages and 100 products; discovery bounds are
1–100 pages and 1–1000 products per execution. Catalog/sitemap proposals use
`bounded_refresh=True`: reaching that planned budget can finish a refresh with
`truncated=True` and incomplete coverage, without turning the planned cap into
a network/extraction failure. There is no persistent frontier guaranteeing
eventual traversal of the entire store; repeated refreshes may revisit the same
initial scope. Other actual crawl failures remain failures.

Supported onboarding adapters are `jsonld` and, for phones, `phone-jsonld`.
Missing usable structured product data requires a dedicated adapter. Currency
is not fabricated: a blank approval field leaves it to the merchant's explicit
data; only select IRR/IRT when supported by evidence. Approval does not guarantee
a successful crawl, complete technical identity, a valid comparable price or
publication of the products.

For a local loop limited to approved proposals, run:

```powershell
& '.\.venv\Scripts\python.exe' -u manage.py run_site_crawls
& '.\.venv\Scripts\python.exe' manage.py run_site_crawls --once
```

The default poll delay is 60 seconds after each cycle; `--poll-seconds` accepts
5–3600. Only enabled, active, non-demo sources linked to approved proposals are
eligible, and the existing scheduler still applies due times and crawl leases.
Default local eager mode executes work in that process without Redis. With
`CELERY_TASK_ALWAYS_EAGER=0`, dispatched tasks require a working broker/worker;
production normally uses the configured worker and beat services. Do not assume
that `runserver` runs a crawler. The broader `auto_crawl` command and default
beat scheduler continue to process eligible legacy sources as well.

Duplicate domains are blocked even when the previous proposal was rejected;
there is no reopen/resubmit UI. Public controls include CSRF, a honeypot, unique
domains and field-size limits, but no per-client submission rate limiter yet.
See the [Persian onboarding guide](../docs/SITE_ONBOARDING.fa.md) for operator
steps, permissions and known limits.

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
Offer and graph references. Explicit typed claims in the selected product or offer title, properties and specification tables can contribute to identity. The category policy controls how labels and units are normalized.
AggregateOffer range boundaries are not treated as confirmed offers. Stores
without usable JSON-LD need a dedicated adapter, not fabricated fallback data.

`jsonld-3` preserves the stable offer identifiers introduced by `jsonld-2`, even for a currently single-offer SKU,
and namespaces configured page IDs by intrinsic product identity. After a fully
successful recrawl, superseded legacy `jsonld-1` variants from visited page URLs
are retired; history and human decisions remain on the original versions.
Partial runs, dry-run, unvisited pages and concurrently refreshed evidence do
not authorize retirement. The run coverage records retired IDs.

Selected product/offer `PropertyValue` rows and explicit units are retained as `_selected_properties`. For a confidently identified direct product, relevant specification tables and selected description excerpts can supply additional evidence. The dedicated digital and clothing adapters also retain selected-scope observations. Ingestion deterministically materializes recognized labels, explicit labelled lines and bounded declarative statements in those selected descriptions; no model is called. Manufacturer identifiers, registry status, package contents and clothing options require observations from the corresponding source record. A retailer page's default package cannot certify multiple distinct selected options. Unknown, conditional or conflicting values remain unresolved. The typed selected-claim policy and materialized fact policy are recorded on new snapshots so historical evidence can still be reconstructed. A change to selected evidence at the same price creates a new observation link and requeues unresolved automatic review unless staff have deferred it.

Approved semantic label mappings are stored per source and category in `identity_label_map`. The backend offers deterministic type-compatible options for unfamiliar selected labels; a reviewer must confirm their meaning against the raw evidence. The next crawl can reuse the label interpretation with independently normalized values; the raw label, value and source remain in the snapshot. Existing known labels, unscoped group fields, conflicting values and unstated numeric units are excluded from this mapping path.

Color is scoped to the selected product or offer. An inherited group color, a list of selectable alternatives, or a conflicting color claim does not establish the color of an orderable SKU. Basic equivalent Persian/English color labels are normalized while shades and compound colors remain distinct. A photo is identified as color-specific only when its selected option establishes that relationship. Photos shared across different recorded colors are treated as general product images. New selected color/image evidence creates an observation link even when the price is unchanged.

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
of which may be explicitly listed. Network responses, including gzip sitemap
responses after decompression, remain byte/time bounded. Missing links,
lazy-loaded JavaScript listings and store-only APIs need a dedicated adapter.
No percentage of an unknown store catalog is invented. Plain legacy
explicit-URL mode checks robots.txt only when
`config.respect_robots=True`; discovery mode checks it, including for additional
explicit URLs. Every source created by the proposal approval workflow sets
`respect_robots=True`, including single-product mode.

For the built-in Farnaa and Technolife sources, configure the live categories
and then expand their recurring scope using the retailers' published sitemaps:

```sh
python manage.py configure_live --refresh-catalog
python manage.py expand_live_catalog
```

Farnaa's product sitemap is filtered by explicit category path segments.
Technolife's `catalog_sitemaps` are filtered by category listing paths, so the
published brand and facet lists discover products without query-string
pagination. Both configurations retain existing seeds and use the existing
bounded discovery and robots checks. The crawl report records discovery limits
and blocked listings; an entire store catalog remains unverified.
The initial larger run can be performed with `crawl` while the periodic
scheduler is stopped. Rerun `expand_live_catalog` after that run to set a
bounded Celery time limit from the measured duration, before resuming the
scheduler.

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
