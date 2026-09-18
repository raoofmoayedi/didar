# Product identity matching

Matching runs after ingestion: `python manage.py match_pending --no-llm`, or Celery task `matching.tasks.match_pending_variants`. Each source revision is evaluated independently. Importing this package does not load or train a model.

Candidate retrieval ranks up to 2,000 active products in the category by exact brand/model, identity agreement and lexical title similarity, then retains 25. Category, known brand/model, technical identity and package conflicts are absolute barriers before ML or LLM. Required fields come from `catalog.profiles`; missing required identity queues review. Color, condition, warranty and registration do not split a canonical product. Membership validation also checks existing cluster members to prevent incomplete records connecting incompatible configurations.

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

ML automation requires probability >= `MATCH_AUTO_THRESHOLD` (default .96) and the difference between first and second candidate >= `MATCH_MIN_MARGIN` (.08). These defaults are conservative configuration values, not a validated service-level claim. Ambiguous cases go to the optional OpenAI-compatible API using `LLM_BASE_URL`, `LLM_API_KEY`, and `LLM_MODEL`. Strict JSON responses and known candidates are required. LLM recommendations require staff review by default: self-reported confidence is never treated as calibrated probability. Optional `LLM_AUTO_MATCH_ENABLED=True` additionally requires independent exact normalized identity equality with a unique candidate, complete required fields and cluster validation; LLM confidence does not authorize the decision. API calls happen outside database transactions. Results and evidence are cached in `AIResult`; missing credentials, bad schemas, provider errors and uncertain output queue staff review.

Staff approvals, rejections and merges append `MatchDecision` and active `MatchLabel` rows. Automatic decisions never become training labels. Decisions record before/after membership, method, model version, scores and reasons. A human decision persists across future automatic matching. Undo only applies to the latest unchanged state, appends an inverse audit record, and deactivates the undone label. Historical decision foreign keys are never repointed during merge. Merges validate all current members, reject conflicting clusters, and use short transactions with row locks. Old source revisions cannot be rematched. SQLite is suitable for local development; PostgreSQL row locks support concurrent workers in production.

Automation captures the latest audit-decision ID as well as membership, so a concurrent approval followed by undo cannot be mistaken for unchanged state. Merge operations carry batch IDs; an old undo cannot reactivate a source retired by a later merge. Undo restores superseded training labels. Empty-source merges are refused because they cannot produce a membership audit record. Whole-cluster validation accumulates every known identity attribute to detect contradictions even when the incoming record has an unknown optional value.
