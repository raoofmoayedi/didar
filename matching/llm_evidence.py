"""Limit LLM extraction to explicit claims in one observation-linked variant."""

import json
import re

from catalog.exact_identity import strict_identity
from catalog.profiles import (
    ALIASES,
    EXACT_CONTRACT,
    EXACT_FIELDS,
    LABELS,
    PROFILES,
    UNKNOWN,
    normalize_attributes,
    normalize_brand,
    normalize_gtin,
    normalize_text,
)
from ingestion.digital_evidence import digital_text_claims, digital_typed_fields
from ingestion.identity_evidence import (
    PROPERTY_LABELS,
    PUBLIC_IDENTITY_SCOPE,
    description_claims,
    property_claims,
)
from ingestion.property_evidence import extract_property_attributes
from ingestion.retailer_claims import explicit_package
from ingestion.retailers import ATTRIBUTE_LABELS
from matching.evidence import evidence_snapshot_for_variant, source_evidence_context

EXACT_VALUE_CHOICES = {
    "registration": {"registered", "unregistered"},
    "activation": {"active", "not_active", "not_applicable"},
    "sim_configuration": {
        "single_sim",
        "dual_sim",
        "single_physical",
        "dual_physical",
        "physical_esim",
        "dual_esim",
        "esim_only",
    },
    "disk_type": {"ssd", "hdd", "ssd+hdd", "sshd"},
}


def _pointer(prefix, *segments):
    return prefix + "".join(
        "/" + str(key).replace("~", "~0").replace("/", "~1") for key in segments
    )


def _quote(raw):
    if isinstance(raw, str):
        return raw
    if type(raw) in (int, float, bool):
        return json.dumps(raw, ensure_ascii=False, allow_nan=False)
    return ""


def _scopes(raw, variant):
    """Keep sibling variant data out, including parent-level descriptions."""
    if "variants" not in raw:
        return [("", raw)]
    items = raw["variants"]
    index, selected = next(
        (index, item)
        for index, item in enumerate(items)
        if isinstance(item, dict)
        and str(item.get("external_id", "default")).strip() == variant.external_id
    )
    specific = (_pointer("", "variants", index), selected)
    return [specific, ("", raw)] if len(items) == 1 else [specific]


def _rows(scopes, fields, *, public_scope=False):
    rows = []
    # Public adapter records may contain a configured registration default.
    # Only the selected observed properties/text can certify these services.
    unverified_service_fields = {"registration", "activation"} if public_scope else set()
    for prefix, item in scopes:
        for key in sorted(fields):
            if key in item and key not in unverified_service_fields:
                rows.append({"source": _pointer(prefix, key), "label": key, "value": item[key]})
        attributes = item.get("attributes", {})
        if isinstance(attributes, dict):
            rows.extend(
                {"source": _pointer(prefix, "attributes", key), "label": key, "value": value}
                for key, value in attributes.items()
                if key not in unverified_service_fields
            )
        retailer = item.get("_retailer_evidence", {})
        properties = retailer.get("properties") if isinstance(retailer, dict) else None
        base = _pointer(prefix, "_retailer_evidence", "properties")
        if isinstance(properties, dict):
            rows.extend(
                {"source": _pointer(base, key), "label": key, "value": value}
                for key, value in properties.items()
            )
        elif isinstance(properties, list):
            rows.extend(
                {
                    "source": _pointer(base, index, "value"),
                    "label": row["label"],
                    "value": row["value"],
                }
                for index, row in enumerate(properties)
                if isinstance(row, dict) and "label" in row and "value" in row
            )
        selected_properties = item.get("_selected_properties")
        if isinstance(selected_properties, list):
            rows.extend(
                {
                    "source": _pointer(prefix, "_selected_properties", index, "value"),
                    "label": row["label"],
                    "value": row["value"],
                }
                for index, row in enumerate(selected_properties)
                if isinstance(row, dict) and "label" in row and "value" in row
            )
    return rows


def _labels(field):
    labels = [
        LABELS.get(field, ""),
        *ATTRIBUTE_LABELS.get(field, []),
        *PROPERTY_LABELS.get(field, []),
    ]
    labels.extend(alias for alias, key in ALIASES.items() if key == field)
    if field == "brand":
        labels.extend(["برند", "نام برند", "manufacturer"])
    if field == "model":
        labels.extend(["مدل", "شماره مدل", "کد مدل", "model number"])
    if field == "package":
        labels.extend(["نوع بسته بندی", "بسته بندی", "نوع بسته"])
    return [label for label in labels if label]


def _disputed_fields(scopes):
    disputed = set()
    for _, scope in scopes:
        retailer = scope.get("_retailer_evidence", {})
        for fields in (
            retailer.get("field_evidence", {}) if isinstance(retailer, dict) else {},
            scope.get("_identity_evidence", {}),
        ):
            if isinstance(fields, dict):
                disputed.update(
                    key
                    for key, claim in fields.items()
                    if isinstance(claim, dict) and claim.get("status") in {"conflict", "ambiguous"}
                )
    return disputed


def _package_claim(variant, scopes, observations):
    # Apply the same explicit-package rule used by retailer ingestion. Mere
    # absence of the word bundle or the presence of a box photo proves nothing.
    labels = [{"label": "package", "value": row["raw"]} for row in observations]
    titles = [
        (field, _pointer(prefix, field), scope.get(field))
        for prefix, scope in scopes
        for field in ("title", "model")
        if isinstance(scope.get(field), str)
    ]
    title = " ".join([variant.title, *(raw for field, _, raw in titles if field == "title")])
    model = " ".join([variant.model, *(raw for field, _, raw in titles if field == "model")])
    value, _ = explicit_package(labels, title, model)
    if value is None:
        return None
    for row in observations:
        if explicit_package({"package": row["raw"]}, "", "")[0] == value:
            return value, row["source"], row["raw"]
    for _, path, raw in titles:
        if explicit_package({}, raw, "")[0] == value:
            return value, path, raw
    return None


def _project_identity(variant, fields):
    attrs = {
        **variant.attributes,
        **{key: value for key, value in fields.items() if key not in {"brand", "model"}},
    }
    return strict_identity(
        variant.category.slug,
        fields.get("brand", variant.brand),
        fields.get("model", variant.model),
        attrs,
    )


def _valid_exact_claim(variant, field, value, baseline):
    if field in EXACT_VALUE_CHOICES and value not in EXACT_VALUE_CHOICES[field]:
        return False
    if field == "gtin" and not normalize_gtin(value):
        return False
    if field == "copy_playable" and type(value) is not bool:
        return False
    proposed = _project_identity(variant, {field: value})
    # An incomplete proposal is useful to review. It must not introduce a
    # contradiction or invalid strictly typed value relative to the current SKU.
    normalized_value = (
        getattr(proposed, field) if field in {"brand", "model"} else proposed.attributes.get(field)
    )
    return normalized_value == value and set(proposed.errors) <= set(baseline.errors)


_UNCERTAIN_TEXT = re.compile(
    r"(?<!\w)(?:اگر|یا|در صورت|در صورتی|ممکن است|قابل انتخاب|بسته به|برخی نسخه ها|"
    r"نسخه های دیگر|سایر مدل ها|نیست|نباشد|مقایسه با|if|or|may|might|optional|"
    r"depending on|other models|other versions|available in|choose|cannot|should|must)(?!\w)"
)
_PRODUCT_REFERENCE = re.compile(
    r"^(?:this (?:product|device|phone|tablet|laptop|item)|این (?:محصول|دستگاه|گوشی|تبلت|لپ تاپ|مدل|کالا))\b"
)


def _selected_text_blocks(scopes):
    """Only the linked item's explicitly scoped text may be sent to the model."""
    prefix, item = scopes[0]
    blocks, size = [], 0
    raw_blocks = item.get("_selected_text")
    if not isinstance(raw_blocks, list):
        return blocks
    for index, block in enumerate(raw_blocks[:8]):
        if not isinstance(block, dict):
            continue
        raw, source = block.get("text"), block.get("source")
        if not isinstance(raw, str) or not isinstance(source, str) or not source.strip():
            continue
        if not raw.strip() or len(source) > 300 or size + len(raw) > 12000:
            continue
        blocks.append(
            {
                "source_path": _pointer(prefix, "_selected_text", index, "text"),
                "source": source,
                "text": raw,
            }
        )
        size += len(raw)
    return blocks


def _text_quotes(text):
    # Require a complete observed sentence/line, so a quote cannot drop the
    # negation, conditional or competing value from the original sentence.
    return [
        chunk.strip()
        for chunk in re.split(r"[\r\n؛;]+|(?<=[.!؟?])\s+", text)
        if 0 < len(chunk.strip()) <= 800
    ]


def _quoted_claims(category, quote, path, fields):
    normalized = normalize_text(quote).rstrip(".!؟?")
    if not normalized or _UNCERTAIN_TEXT.search(normalized):
        return []
    claims = description_claims(category, quote.rstrip(".!؟?"), path)
    # Prose with an explicit named property and an asserted scalar value can
    # support a review proposal, even if the crawler could not parse a table.
    for field in fields:
        for label in sorted(
            {normalize_text(x) for x in [field, *_labels(field)]}, key=len, reverse=True
        ):
            if not label:
                continue
            match = re.fullmatch(
                rf"{re.escape(label)}(?:\s+این\s+(?:محصول|دستگاه|گوشی|تبلت|لپ تاپ|کالا))?\s+(.+?)\s+(?:است|می باشد)",
                normalized,
            ) or re.fullmatch(
                rf"(?:the\s+)?{re.escape(label)}(?:\s+of this (?:product|device|item))?\s+(?:is|equals)\s+(.+)",
                normalized,
            )
            if match:
                claims.extend(
                    property_claims([{"label": label, "value": match[1]}], path, category=category)
                )
                break
    # Selected-product declarative registry/activation/SIM statements are
    # valid review evidence; arbitrary descriptions and comparisons abstain.
    if _PRODUCT_REFERENCE.search(normalized):
        claims.extend(digital_text_claims(category, quote, path))
    return claims


def _consistent_existing(variant, field, value):
    if field == "brand":
        stored = normalize_brand(variant.brand)
    elif field == "model":
        stored = normalize_text(variant.model)
    else:
        stored = normalize_attributes(variant.category.slug, variant.attributes).get(field)
    if normalize_text(stored) in UNKNOWN:
        return True
    return type(stored) is type(value) and stored == value


def _text_options(variant, blocks, requested, permitted, *, include_existing=False):
    """Independently verify meanings of exact selected-description quotations."""
    category = variant.category.slug
    fields = set(requested) - {"brand", "model"}
    baseline = strict_identity(category, variant.brand, variant.model, variant.attributes)
    possibilities = {}
    values = {}
    incompatible = set()
    for claim in permitted.values():
        values.setdefault(claim["field"], set()).add(json.dumps(claim["value"], sort_keys=True))
    for block in blocks:
        path = block["source_path"]
        for quote in _text_quotes(block["text"]):
            for observed in _quoted_claims(category, quote, path, fields):
                field = observed["field"]
                if field not in fields:
                    continue
                try:
                    value = normalize_attributes(
                        category,
                        {
                            field: observed.get("value", observed.get("raw")),
                            "identity_contract": EXACT_CONTRACT,
                        },
                    ).get(field)
                    if value is None or not _valid_exact_claim(variant, field, value, baseline):
                        continue
                    if include_existing and not _consistent_existing(variant, field, value):
                        incompatible.add(field)
                        continue
                except (ValueError, TypeError, KeyError):
                    continue
                values.setdefault(field, set()).add(json.dumps(value, sort_keys=True))
                possibilities[(field, path, quote)] = {
                    "field": field,
                    "source_path": path,
                    "quote": quote,
                    "value": value,
                }
    disputed = {field for field, distinct in values.items() if len(distinct) > 1} | incompatible
    return {
        key: claim for key, claim in possibilities.items() if claim["field"] not in disputed
    }, disputed


def _permitted_claims(
    variant, scopes, requested, *, exact_v2, include_existing=False, public_scope=False
):
    rows = _rows(scopes, requested, public_scope=public_scope)
    selected_rows = _rows(scopes[:1], requested, public_scope=public_scope)
    strict_only = set(EXACT_FIELDS[variant.category.slug]) - set(
        PROFILES[variant.category.slug]["identity"]
    )
    baseline = (
        strict_identity(variant.category.slug, variant.brand, variant.model, variant.attributes)
        if exact_v2
        else None
    )
    disputed = _disputed_fields(scopes)
    category = variant.category.slug
    typed_fields = digital_typed_fields(category) if exact_v2 else set()
    typed_all = property_claims(rows, "snapshot", category=category) if typed_fields else []
    typed_selected = (
        property_claims(selected_rows, "snapshot", category=category) if typed_fields else []
    )
    claims = {}
    for field in sorted(requested - disputed):
        if field in typed_fields:
            observations = [
                claim
                for claim in (typed_selected if field in strict_only else typed_all)
                if claim["field"] == field
            ]
            values = {
                json.dumps(claim.get("value", claim.get("raw")), sort_keys=True)
                for claim in observations
            }
            if len(values) != 1:
                continue
            observed = observations[0]
            value = observed.get("value", observed.get("raw"))
            path, quote = observed["source"], _quote(observed["raw"])
            if (
                not quote.strip()
                or len(quote) > 2000
                or not _valid_exact_claim(variant, field, value, baseline)
                or (include_existing and not _consistent_existing(variant, field, value))
            ):
                continue
            claims[(field, path)] = {
                "field": field,
                "value": value,
                "source_path": path,
                "quote": quote,
            }
            continue
        attributes, fields = extract_property_attributes(
            variant.category.slug,
            selected_rows if exact_v2 and field in strict_only else rows,
            {field: _labels(field)},
        )
        details = fields[field]
        if field == "package":
            accepted = _package_claim(variant, scopes, details["observations"])
            if accepted is None:
                continue
            value, path, raw = accepted
        else:
            if details["status"] != "observed":
                continue
            value = attributes[field]
            row = next(row for row in details["observations"] if "normalized" in row)
            path, raw = row["source"], row["raw"]
            if field == "brand":
                value = normalize_brand(value)
                if len(value) > 100:
                    continue
            if field == "model" and len(value) > 150:
                continue
        quote = _quote(raw)
        if not quote.strip() or len(quote) > 2000 or normalize_text(value) in UNKNOWN:
            continue
        if exact_v2 and not _valid_exact_claim(variant, field, value, baseline):
            continue
        if include_existing and not _consistent_existing(variant, field, value):
            continue
        # All rows for a field must be reconciled before exposing a candidate.
        claims[(field, path)] = {
            "field": field,
            "value": value,
            "source_path": path,
            "quote": quote,
        }
    if exact_v2 and claims:
        combined = _project_identity(
            variant, {claim["field"]: claim["value"] for claim in claims.values()}
        )
        if set(combined.errors) - set(baseline.errors):
            # Do not ask a model to choose which incompatible fact to preserve.
            return {}
    return claims


def _selected_certified_claims(variant, scope, requested):
    """Read already-certified facts from the exact linked selected snapshot."""
    prefix, item = scope
    baseline = strict_identity(
        variant.category.slug, variant.brand, variant.model, variant.attributes
    )
    claims = {}
    selected = item.get("_selected_entity")
    if (
        isinstance(selected, dict)
        and selected.get("source")
        and not selected.get("unresolved_options")
    ):
        for field, normalize in (("brand", normalize_brand), ("model", normalize_text)):
            raw = selected.get(field)
            if (
                field not in requested
                or not isinstance(raw, str)
                or not raw.strip()
                or len(raw) > 2000
            ):
                continue
            value = normalize(raw)
            bound = 100 if field == "brand" else 150
            if (
                value in UNKNOWN
                or len(value) > bound
                or not _consistent_existing(variant, field, value)
                or not _valid_exact_claim(variant, field, value, baseline)
            ):
                continue
            path = _pointer(prefix, "_selected_entity", field)
            claims[(field, path)] = {
                "field": field,
                "source_path": path,
                "quote": raw,
                "value": value,
            }
    # evidence_snapshot_for_variant has already replayed the selected observations
    # against the current identity hash. Only its observed, non-conflicting facts
    # can become full-audit candidates.
    evidence = item.get("_identity_evidence")
    if (
        item.get("_identity_contract") != EXACT_CONTRACT
        or variant.attributes.get("identity_contract") != EXACT_CONTRACT
        or not isinstance(evidence, dict)
    ):
        return claims
    for field in sorted(requested & set(evidence)):
        entry = evidence[field]
        if not isinstance(entry, dict) or entry.get("status") != "observed":
            continue
        value = entry.get("value")
        if type(value) not in {str, int, float, bool}:
            continue
        if not _consistent_existing(variant, field, value) or not _valid_exact_claim(
            variant, field, value, baseline
        ):
            continue
        for index, observation in enumerate(entry.get("observations", [])):
            if (
                not isinstance(observation, dict)
                or not observation.get("source")
                or observation.get("source") == "record.attributes"
                or type(observation.get("normalized")) is not type(value)
                or observation.get("normalized") != value
            ):
                continue
            quote = _quote(observation.get("raw"))
            if not quote.strip() or len(quote) > 2000:
                continue
            path = _pointer(prefix, "_identity_evidence", field, "observations", index, "raw")
            claims[(field, path)] = {
                "field": field,
                "source_path": path,
                "quote": quote,
                "value": value,
            }
            break
    return claims


def extraction_payload(variant, missing_fields=None, *, include_existing=False):
    """Prepare a bounded, revision-specific whitelist and its audit context."""
    linked = evidence_snapshot_for_variant(variant)
    source = source_evidence_context(variant, linked)
    if not variant.is_current or linked["snapshot"] is None:
        return {}, {}, source
    category = variant.category.slug
    attributes = normalize_attributes(category, variant.attributes)
    # Live matching uses exact-v2 even when a historical source revision has
    # not yet been enriched. Demo matching retains its legacy profile scope.
    exact_v2 = (
        attributes.get("identity_contract") == EXACT_CONTRACT
        or not variant.page.source.store.is_demo
    )
    identity_fields = EXACT_FIELDS[category] if exact_v2 else PROFILES[category]["identity"]
    permitted_fields = {"brand", "model", *identity_fields}
    requested = (
        set(permitted_fields)
        if missing_fields is None
        else permitted_fields.intersection(missing_fields)
    )
    if exact_v2 and missing_fields is not None:
        if "article_identifier" in missing_fields:
            requested.update(
                permitted_fields & {"article_number", "style_code", "part_number", "gtin"}
            )
        if "free_size_evidence" in missing_fields:
            requested.update(permitted_fields & {"size_range", "measurements"})
    present = set(attributes)
    present.update(
        field
        for field in ("brand", "model")
        if normalize_text(getattr(variant, field)) not in UNKNOWN
    )
    conflicts = attributes.get("identity_conflicts", [])
    if not isinstance(conflicts, list):
        return {}, {}, source
    requested -= set(conflicts)
    if not include_existing:
        requested -= present
    if not requested:
        return {}, {}, source
    scopes = _scopes(linked["snapshot"].raw_data, variant)
    requested -= _disputed_fields(scopes)
    claims = _permitted_claims(
        variant,
        scopes,
        requested,
        exact_v2=exact_v2,
        include_existing=include_existing,
        public_scope=linked["snapshot"].raw_data.get("_identity_source_scope")
        == PUBLIC_IDENTITY_SCOPE,
    )
    if include_existing and exact_v2:
        certified = _selected_certified_claims(variant, scopes[0], requested)
        certified_fields = {field for field, _ in certified}
        claims = {key: value for key, value in claims.items() if key[0] not in certified_fields}
        claims.update(certified)
    blocks = _selected_text_blocks(scopes) if exact_v2 else []
    if blocks:
        options, disputed = _text_options(
            variant, blocks, requested, claims, include_existing=include_existing
        )
        requested -= disputed
        claims = {key: value for key, value in claims.items() if value["field"] not in disputed}
        paths = {claim["source_path"] for claim in options.values()}
        blocks = [block for block in blocks if block["source_path"] in paths]
    payload = {
        "category": category,
        "variant_id": variant.pk,
        "revision": variant.revision,
        "identity_hash": variant.identity_hash,
        "snapshot_content_hash": linked["snapshot"].content_hash,
        "missing_fields": sorted(requested),
        "permitted_evidence": list(claims.values()),
    }
    if include_existing:
        payload["include_existing"] = True
    if blocks:
        payload["selected_text"] = blocks
    return payload, claims, source


def validate_claims(
    result, permitted, *, variant=None, selected_text=(), missing_fields=(), include_existing=False
):
    """Reject unsupported paths, quotes, types, conflicting values and extra fields."""
    if (
        not isinstance(result, dict)
        or set(result) != {"claims"}
        or not isinstance(result["claims"], list)
    ):
        raise ValueError("LLM extraction requires a claims list.")
    claims = []
    seen = set()
    options, disputed = (
        _text_options(
            variant, selected_text, missing_fields, permitted, include_existing=include_existing
        )
        if variant is not None and selected_text
        else ({}, set())
    )
    for claim in result["claims"]:
        if not isinstance(claim, dict) or set(claim) != {"field", "value", "source_path", "quote"}:
            raise ValueError("Invalid LLM extraction claim.")
        field, path = claim["field"], claim["source_path"]
        if not isinstance(field, str) or not isinstance(path, str) or field in seen:
            raise ValueError("Duplicate or invalid LLM extraction field.")
        if field in disputed or not isinstance(claim["quote"], str):
            raise ValueError("Conflicting or invalid selected source quotation.")
        expected = permitted.get((field, path)) or options.get((field, path, claim["quote"]))
        if (
            expected is None
            or type(claim["value"]) is not type(expected["value"])
            or claim != expected
        ):
            raise ValueError("LLM extraction claim does not match verified source evidence.")
        if (
            include_existing
            and variant is not None
            and not _consistent_existing(variant, field, claim["value"])
        ):
            raise ValueError("LLM extraction cannot contradict an existing verified value.")
        claims.append(expected)
        seen.add(field)
    if variant is not None and selected_text:
        baseline = strict_identity(
            variant.category.slug, variant.brand, variant.model, variant.attributes
        )
        projected = _project_identity(variant, {claim["field"]: claim["value"] for claim in claims})
        if set(projected.errors) - set(baseline.errors):
            raise ValueError("Selected evidence has incompatible identity claims.")
    return {"claims": claims}
