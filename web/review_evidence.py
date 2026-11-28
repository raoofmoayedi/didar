"""Plain-text operator evidence; source claims are never HTML or missing defaults."""

import json
from types import SimpleNamespace

from catalog.comparison_identity import (
    COMPARISON_CONTRACTS,
    catalog_identity,
    comparison_conflicts,
    comparison_identity,
    is_comparison_catalog,
)
from catalog.exact_identity import strict_identity
from catalog.profiles import (
    EXACT_CONTRACT,
    EXACT_FIELDS,
    EXACT_REQUIRED,
    LABELS,
    PROFILES,
    UNKNOWN,
    normalize_attributes,
    normalize_text,
)
from matching.evidence import evidence_snapshot_for_variant, source_evidence_context
from matching.features import entity, hard_conflicts, missing
from web.url_safety import source_product_url

FIELD_LABELS = {"brand": "برند", "model": "مدل", **LABELS}
STATUS_LABELS = {
    "observed": "شاهد استخراج‌شده موجود است",
    "recorded": "ثبت‌شده؛ شاهد خام جزئی ندارد",
    "unverified": "شاهد متصل به این نسخه موجود نیست",
    "missing": "نامشخص",
    "ambiguous": "شاهد مبهم",
    "conflict": "شواهد متناقض",
}
TERM_LABELS = {
    "price_toman": "قیمت ثبت‌شده (تومان)",
    "price_kind": "نوع قیمت",
    "condition": "وضعیت کالا",
    "availability": "موجودی",
    "registration": "رجیستری",
    "shipping_toman": "ارسال (تومان)",
    "color": "رنگ",
    "warranty": "گارانتی",
}


def _plain(value, maximum=2000):
    if value is None:
        return ""
    text = (
        json.dumps(value, ensure_ascii=False, sort_keys=True)
        if isinstance(value, (dict, list))
        else str(value)
    )
    return text if len(text) <= maximum else text[:maximum] + "… [کوتاه‌شده]"


def _known(value):
    return value is not None and normalize_text(value) not in UNKNOWN


def _display(value):
    return _plain(value) if _known(value) else "نامشخص"


def _observations(value):
    if not isinstance(value, list):
        return []
    return [
        {
            "source": _plain(item.get("source")),
            "label": _plain(item.get("label")),
            "raw": _plain(item.get("raw")),
            "normalized": _plain(item.get("normalized")),
        }
        for item in value[:30]
        if isinstance(item, dict)
    ]


def _field_claims(raw, item):
    retailer = raw.get("_retailer_evidence") or {}
    fields = retailer.get("field_evidence") if isinstance(retailer, dict) else None
    claims = dict(fields) if isinstance(fields, dict) else {}
    phone = item.get("_phone_identity_evidence") or {}
    if isinstance(phone, dict):
        package = phone.get("package")
        if isinstance(package, dict):
            claims["package"] = package
        title_attributes = phone.get("title_attributes") or {}
        if isinstance(title_attributes, dict):
            for key, value in title_attributes.items():
                claims.setdefault(
                    key,
                    {
                        "value": value,
                        "status": "observed",
                        "observations": [
                            {
                                "source": "variant.title",
                                "raw": item.get("title") or raw.get("title"),
                                "normalized": value,
                            }
                        ],
                    },
                )
        model_observations = [
            {"source": source, "raw": phone[key]}
            for key, source in (
                ("schema_model", "schema.model"),
                ("title_model", "title.model"),
            )
            if phone.get(key)
        ]
        if model_observations:
            claims.setdefault("model", {"observations": model_observations})
    selected = item.get("_identity_evidence")
    if isinstance(selected, dict):
        claims.update(selected)
    return claims


def _fallback_observation(raw, item, key):
    if key in {"brand", "model"}:
        parent = item if key in item else raw
        path = "variant." if parent is item else "record."
    else:
        specific = item.get("attributes") or {}
        parent = specific if key in specific else raw.get("attributes") or {}
        path = "variant.attributes." if parent is specific else "record.attributes."
    if key not in parent:
        return []
    return [{"source": path + key, "label": "", "raw": _plain(parent[key]), "normalized": ""}]


def _field_rows(variant, linked, *, exact=None):
    category = variant.category.slug
    profile = PROFILES.get(category, {})
    required = {"brand", "model", *profile.get("required", ())}
    keys = ["brand", "model", *profile.get("identity", ())]
    if exact is not None:
        required.update(EXACT_REQUIRED.get(category, ()))
        required.update(exact.missing)
        keys.extend(EXACT_FIELDS.get(category, ()))
        if getattr(exact, "package_basis", "") and "package" not in exact.missing:
            required.discard("package")
    attributes = variant.attributes if isinstance(variant.attributes, dict) else {}
    conflicts = attributes.get("identity_conflicts", [])
    conflicts = set(conflicts) if isinstance(conflicts, list) else set()
    raw = linked["snapshot"].raw_data if linked["snapshot"] else {}
    item = linked["item"] or {}
    claims = _field_claims(raw, item)
    result = []
    for key in dict.fromkeys(keys):
        value = getattr(variant, key) if key in {"brand", "model"} else attributes.get(key)
        claim = claims.get(key, {})
        claim = claim if isinstance(claim, dict) else {}
        observations = _observations(claim.get("observations"))
        status = "recorded" if linked["snapshot"] else "unverified"
        if not _known(value):
            status = "missing"
        claim_status = claim.get("status")
        if "status" in claim and (
            not isinstance(claim_status, str) or claim_status not in STATUS_LABELS
        ):
            # Imported JSON is untrusted: a malformed status must remain
            # inspectable without crashing the queue or claiming verification.
            status = "ambiguous"
        elif claim_status in {"ambiguous", "conflict"}:
            status = claim_status
        elif claim_status == "observed" and _known(value):
            # Claims can be common to a page while this SKU overrides a field.
            # Never show a sibling's page-level evidence as proof of this value.
            try:
                claimed = claim.get("value")
                if key in {"brand", "model"}:
                    equal = normalize_text(claimed) == normalize_text(value)
                else:
                    equal = normalize_attributes(category, {key: claimed}).get(key) == value
                status = "observed" if equal else "conflict"
            except (TypeError, ValueError):
                status = "ambiguous"
        if key in conflicts:
            status = "conflict"
        if linked["snapshot"] and not observations:
            observations = _fallback_observation(raw, item, key)
        result.append(
            {
                "key": key,
                "label": FIELD_LABELS.get(key, key),
                "value": value if _known(value) else None,
                "display_value": _display(value),
                "status": status,
                "status_label": STATUS_LABELS[status],
                "required": key in required,
                "observations": observations,
                "observations_truncated": isinstance(claim.get("observations"), list)
                and len(claim["observations"]) > 30,
            }
        )
    return result


def _candidate_comparison(variant, product, fields):
    try:
        source = entity(variant)
        canonical = entity(product)
        conflict_keys = set(hard_conflicts(variant, product))
        missing_keys = missing(product)
        if is_comparison_catalog(product) and variant.category_id == product.category_id:
            conflict_keys = (conflict_keys & {"brand", "model"}) | set(
                comparison_conflicts(product.category.slug, variant.attributes, product.attributes)
            )
            identity = catalog_identity(product)
            missing_keys = [*identity.missing, *identity.errors]
    except (TypeError, ValueError, KeyError):
        source = {"brand": variant.brand, "model": variant.model, "attributes": {}}
        canonical = {"brand": product.brand, "model": product.model, "attributes": {}}
        conflict_keys, missing_keys = {"invalid_identity"}, []
    rows = []
    for field in fields:
        key = field["key"]
        value = canonical[key] if key in {"brand", "model"} else canonical["attributes"].get(key)
        source_value = source[key] if key in {"brand", "model"} else source["attributes"].get(key)
        if key in conflict_keys or field["status"] in {"ambiguous", "conflict"}:
            status, label = "conflict", "تعارض؛ تأیید ممکن نیست"
        elif not _known(source_value) or not _known(value):
            status, label = "unknown", "برای مقایسه نامشخص است"
        elif source_value == value:
            status, label = "equal", "مقادیر ثبت‌شده برابرند"
        else:
            status, label = "different", "مقادیر ثبت‌شده متفاوتند"
        rows.append(
            {
                "key": key,
                "label": field["label"],
                "source_value": field["display_value"],
                "candidate_value": _display(value),
                "status": status,
                "status_label": label,
            }
        )
    return {
        "product": product,
        "rows": rows,
        "has_conflicts": bool(conflict_keys) or any(row["status"] == "conflict" for row in rows),
        "missing": [FIELD_LABELS.get(key, key) for key in missing_keys],
    }


def build_review_evidence(variant, candidates=(), *, task=None):
    """Presentation only: callers separately enforce staff access and decisions.

    Returned text remains untrusted and must use normal template autoescaping.
    Offer rows describe current stored state; raw claims belong to the explicitly
    dated snapshot. None of these fields reclassifies unknown terms as cash/new.
    """
    linked = evidence_snapshot_for_variant(variant)
    snapshot, observation = linked["snapshot"], linked["observation"]
    exact = None
    task_evidence = getattr(task, "evidence", {})
    policy = task_evidence.get("policy") if isinstance(task_evidence, dict) else None
    stored_attrs = variant.attributes if isinstance(variant.attributes, dict) else {}
    if (
        not variant.page.source.store.is_demo
        and stored_attrs.get("identity_contract") == EXACT_CONTRACT
    ) or (isinstance(policy, str) and policy in COMPARISON_CONTRACTS):
        exact = comparison_identity(
            variant.category.slug,
            variant.brand,
            variant.model,
            variant.attributes,
            contract=policy if isinstance(policy, str) and policy in COMPARISON_CONTRACTS else None,
        )
    elif (
        stored_attrs.get("identity_contract") == EXACT_CONTRACT
        or isinstance(task_evidence, dict)
        and task_evidence.get("policy") == EXACT_CONTRACT
    ):
        exact = strict_identity(
            variant.category.slug, variant.brand, variant.model, variant.attributes
        )
    fields = _field_rows(variant, linked, exact=exact)
    warnings = []
    if snapshot is None:
        warnings.append("شاهد متصل و سازگار با این نسخه پیدا نشد؛ مقادیر ثبت‌شده تأیید منبع نیستند.")
    if linked["skipped_count"]:
        warnings.append("برخی پیوندهای جدیدتر با هویت این نسخه سازگار نبودند و نمایش داده نشدند.")
    offers = []
    item = linked["item"] or {}
    for offer in variant.offers.select_related("seller").order_by("pk"):
        raw_claims = [
            {"kind": label, "text": _plain(item[key])}
            for key, label in (
                ("_condition_evidence", "شاهد وضعیت کالا"),
                ("_stock_evidence", "شاهد موجودی"),
                ("_price_evidence", "شاهد قیمت"),
                ("_registration_evidence", "شاهد رجیستری"),
            )
            if key in item and observation and observation.offer_id == offer.pk
        ]
        offers.append(
            {
                "id": offer.pk,
                "seller": _plain(offer.display_seller),
                "last_seen_at": offer.last_seen_at,
                "terms": [
                    {"key": key, "label": label, "value": _display(getattr(offer, key))}
                    for key, label in TERM_LABELS.items()
                ],
                "raw_claims": raw_claims,
            }
        )
    snapshot_url = (
        source_product_url(
            SimpleNamespace(url=snapshot.raw_data.get("url", ""), source=variant.page.source)
        )
        if snapshot
        else ""
    )
    return {
        "token_source": source_evidence_context(variant, linked),
        "source_url": source_product_url(variant.page),
        "revision": variant.revision,
        "is_current": variant.is_current,
        "snapshot_status": linked["status"],
        "snapshot": {
            "id": snapshot.pk,
            "fetched_at": snapshot.fetched_at,
            "observed_at": observation.observed_at,
            "observation_id": observation.pk,
            "parser_version": _plain(snapshot.parser_version),
            "content_hash": _plain(snapshot.content_hash),
            "source_url": snapshot_url,
        }
        if snapshot
        else None,
        "fields": fields,
        "missing": list(
            dict.fromkeys(
                [field["label"] for field in fields if field["required"] and field["value"] is None]
                + ([FIELD_LABELS.get(key, key) for key in exact.missing] if exact else [])
            )
        ),
        "conflicts": list(
            dict.fromkeys(
                [field["label"] for field in fields if field["status"] in {"ambiguous", "conflict"}]
                + (list(exact.errors) if exact else [])
            )
        ),
        "offers": offers,
        "candidates": [_candidate_comparison(variant, product, fields) for product in candidates],
        "warning": " ".join(warnings),
    }
