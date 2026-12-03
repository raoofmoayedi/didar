# Product identity matching

Matching runs after ingestion via `python manage.py match_pending`, or the Celery task `matching.tasks.match_pending_variants`. Each source revision is evaluated independently. Normal matching, recovery of missing observations, and candidate review do not call an LLM or require a GPU, model server, API key or internet connection. The legacy `--no-llm`, `use_llm` and `full_llm_analysis` arguments are accepted for compatibility only.

Live digital catalog matching uses `exact-v5` in `catalog/comparison_identity.py`, with `exact-v6` for non-iPhone phones. A standard retail-box declaration and an omitted box declaration use the same comparison identity. Explicit contents, bundles, quantities and camera optical configurations remain distinct. The category profile can make some specifications supplementary when a selected retail-unit GTIN or manufacturer part number establishes the version. For example, an audio device with a verified part number can match when one seller omits ANC. An explicit conflict on ANC still blocks that cohort. Laptop VRAM is supplementary for clearly integrated graphics. Storage and SIM configuration still apply. Registration remains mandatory for iPhone and cellular tablet identities. For new non-iPhone phone canonicals, recorded registration is an offer-level observation, independent of the product key and default price eligibility.

Each CatalogProduct records its comparison policy, and its members are checked by that policy. Existing `exact-v2`, `exact-v3` and `exact-v4` keys retain their rules. Clothing uses `exact-v3`. One selected SKU with a complete, verified identity can create a canonical product. Later offers with the same verified identity can join it after the existing compatibility checks. Matching validates the identifier and any explicit commercial composition against the selected SKU's linked snapshot. Ambiguous candidates go to review.

Use `python manage.py audit_exact_catalog --limit 5000` to inspect coverage and existing links requiring review without changing the catalog or calling a model. Use `python manage.py match_pending --include-reviewed --limit 100` to reconsider stored evidence under the current policy. Resume bounded batches with `--after-id` using the reported `last_variant_id`. If a previous parser did not record a required fact, obtain a new source observation; the matching worker does not change the past snapshot or invent a fresh price. Deferred and human-verified memberships are preserved.

## Identity and supplementary specifications

| Category / subject | Comparison treatment |
| --- | --- |
| Brand/model, storage, RAM, hardware configuration, applicable registry/activation/SIM configuration, regional and manufacturer identifiers | Retain the category's exact discriminators and required fields. An unknown required field is not a wildcard. |
| Apparel | Article/style identifier, selected size, sizing system, colorway and quantity determine the orderable option. Free-size needs a stated range or measurements. Material, fit, pattern and similar descriptions can supplement a fully identified article; observed disagreements still block grouping. |
| Redundant recorded values | A SIM count already determined by the exact SIM configuration, or the component capacity of a single-disk SSD/HDD, can be absent without splitting otherwise identical products. A contradictory count or capacity is rejected. |
| Commercial package | For digital products, ordinary boxes do not require a declaration. Explicit contents and commercial bundle types and quantities still distinguish variants. Generic declarations such as “standard” in a contents field are not a list of items. Camera offers need an identified lens, an explicit body/kit declaration or selected retail-unit GTIN. An ambiguous bundle claim requires review. Apparel retains its article/quantity policy. |
| Offer terms | Digital color, warranty, condition, price, stock and shipping remain attached to the corresponding offer. Apparel size/color variants have separate CatalogProducts. |

All known technical observations are checked as a cohort before any membership changes. Missing supplementary data cannot bridge conflicting known values. Agreed supplementary values are retained for display and search. Price queries and historical observations are guarded by the canonical product's own policy, not by an unversioned similarity score.

The audit includes the scanned scope, coverage by category and source, missing identity fields, source-evidence gaps, pending blockers and prospective exact peer groups that would create or attach a canonical product. Use `--category` to focus on one category and `--example-limit` to bound detailed examples. A truncated scan is a conservative preview of the sampled rows; the actual matching transaction revalidates the current identity, evidence and memberships before making changes.

The model uses a scaled logistic-regression baseline with ten inspectable pair features and a separately fitted Platt calibrator. Product families on either side of a labeled pair, and declared `group` values, are unioned before train/calibration/test splitting (60/20/20). Therefore repeated merchant examples and connected positive/negative entity pairs stay together. The untouched held-out rows and split family identifiers are persisted with the model. Insufficient independent groups or one-class splits fail with an actionable error.

```powershell
python manage.py train_matcher --synthetic
python manage.py evaluate_matcher
python manage.py train_matcher --dataset data/labeled_pairs.jsonl
python manage.py train_matcher --database-labels
python manage.py evaluate_matcher --dataset data/unseen_pairs.jsonl
```

Synthetic scores are explicitly labeled demonstration results, not production quality evidence. A synthetic artifact cannot automatically match non-demo merchant data. Production quality must be assessed on manually labeled, unseen families. Artifacts use joblib and must come from trusted local training; never load arbitrary uploaded pickle/joblib files.

Artifacts also contain a fingerprint of the normalization policy source. Changes to category normalization require retraining; incompatible, corrupt or failed inference results route to review. Training rejects malformed entities, conflicting duplicate labels and positive labels that contradict hard identity rules. Database training excludes inactive or undone labels and rejects unrecognized label values.

JSON arrays and JSONL are accepted. Each row has `left`, `right`, `label` (0/1 or `same`/`different`) and an optional `group`. Each entity has category slug, brand, model, title and attributes. Use the category's canonical attribute names. For example:

```json
{"left":{"category":"phone","brand":"Samsung","model":"Galaxy S24","title":"Samsung Galaxy S24 256 GB","attributes":{"storage_gb":256,"ram_gb":8,"network":"5g","package":"standard"}},"right":{"category":"phone","brand":"Samsung","model":"Galaxy S24","title":"گوشی سامسونگ S24 ظرفیت 256 گیگ","attributes":{"storage_gb":256,"ram_gb":8,"network":"5g","package":"standard"}},"label":1,"group":"samsung-galaxy-s24"}
```

The legacy ML experiment uses `MATCH_AUTO_THRESHOLD` and `MATCH_MIN_MARGIN` in demo mode. In the live catalog, crawlers extract public structured data and selected HTML evidence into a standard JSON record. Ingestion persists a `PageSnapshot`, validates and normalizes the selected offer/SKU data, and stores the corresponding `RetailerVariant`, `Offer` and price observations. Matching evaluates the exact identity contract against this evidence.

Ingestion materializes typed selected property rows, recognized labels, explicit labelled lines and bounded declarative descriptions using `ingestion/deterministic_claims.py`. Raw facts, path and observation provenance remain in the snapshot. Conditional, contradictory, malformed or unscoped observations remain unresolved. Historical snapshots can supply deterministic recovery candidates and a source quotation in the review, but never rewrite their identity revision. A routine price or stock update with unchanged identity evidence leaves the existing review in place. New identity evidence at the same price can trigger a new matching review.

Unfamiliar selected property labels receive deterministic, type-compatible mapping options, not automatic semantic decisions. The operator can approve a specific interpretation from the review page with source-edit permission or through `approve_identity_label_mapping --review-id ID --label LABEL --field FIELD`. The stored approval is scoped to that source and category, includes the originating snapshot and review, and is reused during subsequent crawls. The backend validates each value and its units. Approval never fills an absent product fact or rewrites historic observations.

## Optional independent diagnostic

The model integration is used for explicit evidence diagnostics. `python manage.py analyze_catalog_llm --limit 20 --batch-size 2 --max-requests 2` sends up to two selected SKU evidence items in each request and at most two requests in the run. By default it examines missing identity fields on unmatched current SKUs, with `--include-existing` available for a full identity audit. `--category`, `--source` and `--after-id` narrow or resume the scan. Every result is validated against its own selected evidence; cached valid results can be used in later batches without a model request. The default catalog budget is ten requests per UTC day, three per run, two evidence items and 16,000 characters per request, and a 600-second pause after a rate limit. These limits use `CATALOG_LLM_DAILY_REQUEST_LIMIT`, `CATALOG_LLM_REQUESTS_PER_RUN`, `CATALOG_LLM_BATCH_SIZE`, `CATALOG_LLM_MAX_BATCH_CHARS` and `CATALOG_LLM_RATE_LIMIT_COOLDOWN`. The durable `AIResult` request records count attempts, including errors, across workers. This diagnostic uses recorded source evidence and exposes no internal revision identifiers to the provider. Matching decisions and memberships require the existing independent evidence policy. The `matching.tasks.analyze_catalog_batches` Celery task is available for explicit invocation; regular crawling and scheduling continue their deterministic workflow.

Price-only or stock-only changes do not invalidate a selected identity result: cached model claims are revalidated against the current snapshot and retain its current audit context. A mapping approval still checks the original immutable evidence, and refuses changed selected identity evidence. New source values and quotation paths are interpreted and validated afresh.

Digital colors remain offer-level options under the exact technical product; color, price, availability and the displayed image are scoped to the selected offer. Verified clothing article/style families may display size and color siblings together, with a separate CatalogProduct, offer cohort and price for every exact configuration. Equivalent basic color labels are normalized on new selected clothing evidence using the versioned policy; historical keys and snapshots remain unchanged. A historical canonical with an equivalent color label and a different stored key requires reverification before membership is changed. Search and price filters recognize equivalent existing labels without rewriting the catalog.

For an explicitly requested API diagnostic with no paid inference, keep `LLM_PROVIDER=auto`, set `LLM_BASE_URL=https://openrouter.ai/api/v1`, provide `LLM_API_KEY` privately, select a currently available explicit `:free` model in `LLM_MODEL` and set `LLM_RESPONSE_FORMAT=json_object` (or `json_schema` for a provider supporting it). Live requests enforce the free model suffix, zero provider price caps and disabled paid fallbacks. Leave these settings unset for normal operation.

Local CPU inference is another supported provider. Start Ollama with its server bound to loopback, GPU devices disabled and `OLLAMA_NO_CLOUD=1`. Download a suitable local model, then configure the Django or Celery process. For example, on Windows PowerShell:

```powershell
$env:LLM_PROVIDER = 'ollama'
$env:LLM_API_KEY = ''
$env:LLM_BASE_URL = 'http://127.0.0.1:11434'
$env:LLM_MODEL = 'qwen3:4b'
$env:LLM_RESPONSE_FORMAT = 'json_schema'
$env:LLM_LOCAL_TIMEOUT = '180'
python manage.py analyze_catalog_llm --limit 10
```

Local requests send `num_gpu=0`, an 8192-token context, up to 1500 output tokens, the structured response schema and disabled thinking. The endpoint must use a numeric loopback address or localhost and a local model name. Requests use a direct connection with machine HTTP proxy and credential discovery disabled. Ollama does not require a key for local inference. An unavailable local service or invalid response routes through the existing review fallback. Verify Ollama model residency with `ollama ps` and check that the processor is 100% CPU. An inference host separated from the worker requires a separately configured private relay terminating at the worker's loopback interface. [Ollama native chat API](https://docs.ollama.com/api/chat), [server settings and CPU verification](https://docs.ollama.com/faq).

The optional llama.cpp bridge implements the same local `/api/chat` request and response contract. With the bridge running locally, select `LLM_PROVIDER=llama_cpp`, set `LLM_BASE_URL` to its loopback address and port, and use the model name that the bridge serves. It uses the same evidence validation and a separate provider-specific cache namespace. See the [local CPU inference setup](../docs/local-llm.md).

The example environment contains an illustrative provider and model configuration. Model availability and schema support must be checked separately before an explicit experiment; they have no bearing on deterministic matching.

Staff approvals, rejections and merges append `MatchDecision` and active `MatchLabel` rows. Automatic decisions never become training labels. Decisions record before/after membership, method, model version, scores and reasons. A human decision persists across future automatic matching. Undo only applies to the latest unchanged state, appends an inverse audit record, and deactivates the undone label. Historical decision foreign keys are never repointed during merge. Merges validate all current members, reject conflicting clusters, and use short transactions with row locks. Old source revisions cannot be rematched. SQLite is suitable for local development; PostgreSQL row locks support concurrent workers in production.

Automation captures the latest audit-decision ID as well as membership, so a concurrent approval followed by undo cannot be mistaken for unchanged state. Merge operations carry batch IDs; an old undo cannot reactivate a source retired by a later merge. Undo restores superseded training labels. Empty-source merges are refused because they cannot produce a membership audit record. Whole-cluster validation accumulates every known identity attribute to detect contradictions even when the incoming record has an unknown optional value.
