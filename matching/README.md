# Product identity matching

Matching runs after ingestion via `python manage.py match_pending --no-llm`, or the Celery task `matching.tasks.match_pending_variants`. Each source revision is evaluated independently. Importing this package does not load or train a model.

Live catalog matching uses the versioned `exact-v2` contract in `catalog/exact_identity.py` and `catalog/profiles.py`. It validates category-specific identifiers, selected SKU evidence, and canonical membership. Complete exact identities can automatically join an existing exact canonical, or create one with corroboration from two distinct source stores or an explicitly trusted structured source. A missing or contradictory required attribute, unsupported source evidence, and ambiguous legacy canonical groups require review. Registration and activation distinguish applicable phone/tablet variants. Clothing size, size system, manufacturer article and colorway distinguish exact products. Offer terms such as warranty and condition remain offer-level data; digital offer colors are separately filterable. Each exact size or technical configuration has its own BaseProduct under a ProductFamily. Neither image similarity nor model confidence authorizes a live merge.

Use `python manage.py audit_exact_catalog --limit 5000` to inspect coverage and existing links requiring review without changing the catalog or calling a model. Use `python manage.py match_pending --include-reviewed --no-llm --limit 100` to recheck pending reviews. Deferred and human-verified memberships are preserved. Legacy groups are retained for manual verification and no historical membership is silently rewritten.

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

The legacy ML experiment uses `MATCH_AUTO_THRESHOLD` and `MATCH_MIN_MARGIN` in demo mode. Live matching remains deterministic. For ambiguous live records the optional LLM extracts explicit identity claims with the exact raw snapshot path and quoted value, or recommends one of the supplied candidates for staff review. The backend validates each claim against the selected SKU evidence and category contract. Valid suggestions and their source revision are recorded in the review and cached in `AIResult`. The live path never writes LLM-derived attributes or changes product membership based on the response. API calls happen outside database transactions. Missing credentials, bad schemas, rate limits and provider errors preserve review and ordinary matching.

The extraction prompt also receives bounded selected-SKU description excerpts when they contain independently verifiable evidence for missing fields. Each text proposal must quote a complete original sentence or labelled line at its exact snapshot path. The backend checks the normalized meaning, rejects contradictory and conditional claims and keeps sibling descriptions out of the request. New evidence at the same price can trigger another matching review; unchanged evidence reuses the cached result.

Digital colors remain offer-level options under the exact technical product; color, price, availability and the displayed image are scoped to the selected offer. Verified clothing article/style families may display size and color siblings together, with a separate BaseProduct, offer cohort and price for every exact configuration. Equivalent basic color labels are normalized on new selected clothing evidence using the versioned policy; historical keys and snapshots remain unchanged. A historical canonical with an equivalent color label and a different stored key requires reverification before membership is changed. Search and price filters recognize equivalent existing labels without rewriting the catalog.

For CPU-only operation with no paid inference, set `LLM_BASE_URL=https://openrouter.ai/api/v1`, provide `LLM_API_KEY` privately, select a currently available explicit `:free` model in `LLM_MODEL` and set `LLM_RESPONSE_FORMAT=json_object` (or `json_schema` for a provider supporting it). Live requests enforce the free model suffix, zero provider price caps and disabled paid fallbacks. Leaving the key/model empty or using `--no-llm` keeps the deterministic flow functional. No local model or GPU is required.

The example environment uses `baidu/ernie-5.5-flash-preview:free` with `json_schema`. OpenRouter lists this model as free and schema-compatible; its real product-matching quality requires an API-key-backed evaluation, and availability may change. [Model details](https://openrouter.ai/baidu/ernie-5.5-flash-preview:free).

Staff approvals, rejections and merges append `MatchDecision` and active `MatchLabel` rows. Automatic decisions never become training labels. Decisions record before/after membership, method, model version, scores and reasons. A human decision persists across future automatic matching. Undo only applies to the latest unchanged state, appends an inverse audit record, and deactivates the undone label. Historical decision foreign keys are never repointed during merge. Merges validate all current members, reject conflicting clusters, and use short transactions with row locks. Old source revisions cannot be rematched. SQLite is suitable for local development; PostgreSQL row locks support concurrent workers in production.

Automation captures the latest audit-decision ID as well as membership, so a concurrent approval followed by undo cannot be mistaken for unchanged state. Merge operations carry batch IDs; an old undo cannot reactivate a source retired by a later merge. Undo restores superseded training labels. Empty-source merges are refused because they cannot produce a membership audit record. Whole-cluster validation accumulates every known identity attribute to detect contradictions even when the incoming record has an unknown optional value.
