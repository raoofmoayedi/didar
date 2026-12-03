"""Read-only, explicitly bounded evidence packets for phone reference review.

This is a machine inventory of evidence, never a human label, a matching
decision, or an estimate of matching accuracy. Callers choose the page scope.
"""

from collections import Counter
from datetime import timedelta
from itertools import combinations
from urllib.parse import urlsplit

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from catalog.models import RetailerProductPage, RetailerVariant
from catalog.profiles import UNKNOWN, normalize_text
from ingestion.money import parse_money
from ingestion.retailer_claims import condition_claim, stock_claim
from matching.evidence import _snapshot_item, evidence_snapshot_for_variant, source_evidence_context
from matching.features import entity, hard_conflicts
from web.review_evidence import STATUS_LABELS, _field_claims, _field_rows

REQUIRED_FIELDS = ("brand", "model", "storage_gb", "ram_gb", "network", "package")
OFFER_TERMS = (
    "price_toman",
    "price_kind",
    "availability",
    "condition",
    "registration",
    "shipping_toman",
    "color",
    "warranty",
)


def validate_reference_plan(plan):
    """Validate the complete explicit scope before reading any live evidence."""
    if not isinstance(plan, dict) or set(plan) != {"schema_version", "label", "cases"}:
        raise ValueError("Plan requires exactly schema_version, label, and cases.")
    if type(plan["schema_version"]) is not int or plan["schema_version"] != 1:
        raise ValueError("Unsupported reference plan schema_version.")
    if not isinstance(plan["label"], str) or not plan["label"].strip():
        raise ValueError("Plan label must be nonempty text.")
    if not isinstance(plan["cases"], list) or not plan["cases"]:
        raise ValueError("Plan cases must be a nonempty list.")
    identifiers = set()
    for case in plan["cases"]:
        if not isinstance(case, dict) or set(case) != {"id", "kind", "page_ids", "reason"}:
            raise ValueError("Each case requires exactly id, kind, page_ids, and reason.")
        if not isinstance(case["id"], str) or not case["id"].strip() or case["id"] in identifiers:
            raise ValueError("Case IDs must be unique nonempty strings.")
        identifiers.add(case["id"])
        if not isinstance(case["kind"], str) or case["kind"] not in {
            "candidate",
            "conflict_control",
        }:
            raise ValueError("Case kind must be candidate or conflict_control.")
        if not isinstance(case["reason"], str) or not case["reason"].strip():
            raise ValueError("Case reason must be nonempty text.")
        ids = case["page_ids"]
        if not isinstance(ids, list) or not ids:
            raise ValueError("Each case must explicitly list its page IDs.")
        if any(type(pk) is not int or not 0 < pk <= 9223372036854775807 for pk in ids):
            raise ValueError("Page IDs must be positive database integers.")
        if len(ids) != len(set(ids)):
            raise ValueError("A case cannot repeat a page ID.")
    return plan


def _host(url):
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return ""
        return parsed.hostname.lower().removeprefix("www.").rstrip(".")
    except ValueError:
        return ""


def _known(value):
    return value is not None and normalize_text(value) not in UNKNOWN


def _observed_claim(claim):
    return (
        isinstance(claim, dict)
        and claim.get("status") == "observed"
        and isinstance(claim.get("observations"), list)
        and any(
            isinstance(row, dict) and row.get("source") and _known(row.get("raw"))
            for row in claim["observations"]
        )
    )


def _offer_link(offer, variant, identity_link):
    """Every offer needs its own observation; sibling evidence is not transferable."""
    if identity_link["snapshot"] is None:
        return None, None
    chosen = identity_link["observation"]
    if chosen.offer_id == offer.pk:
        return chosen, identity_link["item"]
    for observation in (
        offer.observations.filter(snapshot__isnull=False)
        .select_related("snapshot")
        .order_by("-observed_at", "-pk")
        .iterator(chunk_size=100)
    ):
        item = _snapshot_item(observation.snapshot, variant)
        if item is not None:
            return observation, item
    return None, None


def _offer_report(offer, variant, linked, now):
    observation, item = _offer_link(offer, variant, linked)
    item = item or {}
    terms = {key: getattr(offer, key) for key in OFFER_TERMS}
    raw_claims = {
        key: item[key]
        for key in (
            "_condition_evidence",
            "_price_evidence",
            "_stock_evidence",
            "_registration_evidence",
        )
        if key in item
    }
    blockers = []
    stored_blockers = []
    expected = {
        "price_kind": "cash",
        "condition": "new",
        "availability": "in_stock",
        "registration": "registered",
    }
    for key, value in expected.items():
        if terms[key] != value:
            stored_blockers.append(f"{key}:{terms[key]}")
    if not offer.price_toman or offer.price_toman <= 0:
        stored_blockers.append("price_missing_or_nonpositive")
    if not offer.seller.is_active or offer.seller.is_demo:
        stored_blockers.append("seller_inactive_or_demo")
    if offer.last_seen_at < now - timedelta(hours=settings.PRICE_MAX_AGE_HOURS):
        stored_blockers.append("stale_price")
    if offer.last_seen_at > now + timedelta(minutes=5):
        stored_blockers.append("future_price")
    current_matches = bool(observation) and (
        observation.price_toman == offer.price_toman
        and observation.availability == offer.availability
        and observation.observed_at == offer.last_seen_at
        and all(
            observation.conditions.get(key) == terms[key]
            for key in OFFER_TERMS
            if key not in {"price_toman", "availability"}
        )
    )
    if observation is None:
        blockers.append("missing_exact_offer_evidence")
    elif not current_matches:
        blockers.append("current_offer_differs_from_observation")
    statuses = {
        key: "unverified"
        for key in ("price_toman", "price_kind", "condition", "availability", "registration")
    }
    condition = item.get("_condition_evidence")
    if isinstance(condition, dict) and condition.get("status") in {"conflict", "ambiguous"}:
        statuses["condition"] = condition["status"]
    elif _observed_claim(condition):
        values = {
            normalize_text(row.get("value")) or condition_claim(row.get("raw"))
            for row in condition["observations"]
            if isinstance(row, dict)
        }
        statuses["condition"] = "observed" if values == {offer.condition} else "conflict"
    stock = item.get("_stock_evidence")
    if isinstance(stock, dict) and stock.get("source") and "raw" in stock:
        value = stock_claim(stock["raw"])
        statuses["availability"] = (
            "observed" if value != "unknown" and value == offer.availability else "unverified"
        )
    price = item.get("_price_evidence")
    raw_numeric_toman = None
    if isinstance(price, dict) and price.get("source"):
        amount = price.get("raw_discounted_price")
        if amount is None:
            amount = price.get("raw_price", price.get("raw"))
        try:
            currency = item.get("currency", observation.snapshot.raw_data.get("currency"))
            raw_numeric_toman = parse_money(amount, currency)
        except (TypeError, ValueError):
            pass
        if raw_numeric_toman and raw_numeric_toman == offer.price_toman:
            statuses["price_toman"] = "observed"
        if (
            price.get("policy") == "regular_toman_price_excludes_loan_bnpl"
            and item.get("price_kind") == offer.price_kind == "cash"
            and statuses["price_toman"] == "observed"
        ):
            statuses["price_kind"] = "observed_parser_policy"
    registration = item.get("_registration_evidence")
    config = variant.page.source.config
    source_defaults = config.get("defaults", {}) if isinstance(config, dict) else {}
    configured_registration = (
        source_defaults.get("registration") if isinstance(source_defaults, dict) else None
    )
    if _observed_claim(registration):
        values = {
            normalize_text(row.get("value", row.get("normalized")))
            for row in registration["observations"]
            if isinstance(row, dict)
        }
        statuses["registration"] = "observed" if values == {offer.registration} else "conflict"
    elif configured_registration and configured_registration == offer.registration:
        statuses["registration"] = "source_default_unverified"
    elif _known(item.get("registration")):
        statuses["registration"] = "recorded_unverified"
    for key, status in statuses.items():
        if status not in {"observed", "observed_parser_policy"}:
            blockers.append(f"{key}_evidence:{status}")
    return {
        "id": offer.pk,
        "seller_id": offer.seller_id,
        "seller": offer.display_seller,
        "last_seen_at": offer.last_seen_at.isoformat(),
        "terms": terms,
        "observation_id": observation.pk if observation else None,
        "observed_at": observation.observed_at.isoformat() if observation else None,
        "snapshot_id": observation.snapshot_id if observation else None,
        "snapshot": {
            "id": observation.snapshot_id,
            "fetched_at": observation.snapshot.fetched_at.isoformat(),
            "content_hash": observation.snapshot.content_hash,
            "parser_version": observation.snapshot.parser_version,
        }
        if observation
        else None,
        "raw_claims": raw_claims,
        "raw_numeric_toman": raw_numeric_toman,
        "evidence_status": statuses,
        "current_matches_observation": current_matches,
        "source_registration_default": configured_registration,
        "stored_terms_eligible": not stored_blockers,
        "stored_terms_blockers": stored_blockers,
        "evidence_complete": not blockers,
        "blockers": blockers,
    }


def _variant_report(variant, now):
    linked = evidence_snapshot_for_variant(variant)
    fields = _field_rows(variant, linked)
    blockers = []
    try:
        normalized = entity(variant)
    except (TypeError, ValueError, KeyError):
        normalized = {"category": "phone", "brand": None, "model": None, "attributes": {}}
        blockers.append("invalid_normalized_identity")
    claims = (
        _field_claims(linked["snapshot"].raw_data, linked["item"]) if linked["snapshot"] else {}
    )
    for field in fields:
        key = field["key"]
        field["required_for_reference"] = key in REQUIRED_FIELDS
        field["normalized_value"] = (
            normalized.get(key) if key in {"brand", "model"} else normalized["attributes"].get(key)
        )
        # A status flag without a raw source claim does not prove a fact.
        if field["status"] == "observed" and not _observed_claim(claims.get(key)):
            field["status"] = "recorded"
            field["status_label"] = STATUS_LABELS["recorded"]
        if key in REQUIRED_FIELDS and field["status"] != "observed":
            blockers.append(f"identity:{key}:{field['status']}")
        elif field["status"] in {"ambiguous", "conflict"}:
            blockers.append(f"identity:{key}:{field['status']}")
    offers = [
        _offer_report(offer, variant, linked, now)
        for offer in variant.offers.select_related("seller").order_by("pk")
    ]
    if not offers:
        blockers.append("no_offers")
    for offer in offers:
        blockers.extend(f"offer:{offer['id']}:{code}" for code in offer["blockers"])
    product = variant.product
    package = next(field for field in fields if field["key"] == "package")
    legacy_package = "not_detected"
    if product and _known(product.attributes.get("package")) and package["status"] != "observed":
        legacy_package = "canonical_package_without_current_source_proof"
    elif _known(package["value"]) and package["status"] != "observed":
        legacy_package = "recorded_package_without_source_proof"
    if legacy_package != "not_detected":
        blockers.append("unreconciled_legacy_package")
    if product and (not product.is_active or product.is_demo):
        blockers.append("canonical_product_inactive_or_demo")
    return {
        "id": variant.pk,
        "page_id": variant.page_id,
        "external_id": variant.external_id,
        "revision": variant.revision,
        "identity_hash": variant.identity_hash,
        "title": variant.title,
        "status": variant.status,
        "is_current": variant.is_current,
        "current_product_id": variant.product_id,
        "human_verified_flag": variant.human_verified,
        "tasks": list(variant.reviews.order_by("pk").values("id", "status", "reason")),
        "human_decisions": [
            {
                **row,
                "created_at": row["created_at"].isoformat(),
                "reverted_at": row["reverted_at"].isoformat() if row["reverted_at"] else None,
            }
            for row in variant.decisions.filter(method="human", actor__isnull=False)
            .order_by("pk")
            .values(
                "id", "actor_id", "decision", "product_id", "reason", "created_at", "reverted_at"
            )
        ],
        "identity": {
            "category": normalized["category"],
            "brand": normalized["brand"],
            "model": normalized["model"],
            "attributes": normalized["attributes"],
        },
        "fields": fields,
        "snapshot": source_evidence_context(variant, linked),
        "skipped_evidence_links": linked["skipped_count"],
        "offers": offers,
        "legacy_package_status": legacy_package,
        "canonical_package": product.attributes.get("package") if product else None,
        "blockers": sorted(set(blockers)),
    }


@transaction.atomic
def build_reference_report(plan, *, now=None):
    """Build JSON-safe current evidence; no writes, fetches, labels, or matching calls.

    The transaction provides a consistent read snapshot on SQLite. Other engines'
    consistency follows their configured transaction isolation. Raw evidence is
    untrusted text/data: HTML renderers must escape it and validate link URLs.
    """
    validate_reference_plan(plan)
    now = now or timezone.now()
    page_ids = sorted({pk for case in plan["cases"] for pk in case["page_ids"]})
    pages = RetailerProductPage.objects.select_related("source__store").in_bulk(page_ids)
    absent = set(page_ids) - pages.keys()
    if absent:
        raise ValueError(f"Unknown page IDs: {sorted(absent)}")
    variants = list(
        RetailerVariant.objects.filter(page_id__in=page_ids, is_current=True)
        .select_related("page__source__store", "category", "product")
        .order_by("page_id", "pk")
    )
    by_page = {pk: [] for pk in page_ids}
    for variant in variants:
        if variant.category.slug != "phone":
            raise ValueError(f"Page {variant.page_id} has a non-phone current variant.")
        by_page[variant.page_id].append(variant)
    page_rows = {}
    for pk, page in pages.items():
        source, store = page.source, page.source.store
        if not source.enabled or not store.is_active or store.is_demo:
            raise ValueError(f"Page {pk} is inactive or belongs to a demo source.")
        if not by_page[pk]:
            raise ValueError(f"Page {pk} has no current phone variants.")
        hostname = _host(page.url)
        if not hostname:
            raise ValueError(f"Page {pk} has no valid HTTP source hostname.")
        page_rows[pk] = {
            "id": pk,
            "url": page.url,
            "title": page.title,
            "source_id": source.pk,
            "source_key": source.key,
            "store_id": store.pk,
            "store": store.name,
            "hostname": hostname,
            "variant_ids": [v.pk for v in by_page[pk]],
        }
    reports = {variant.pk: _variant_report(variant, now) for variant in variants}
    cases = []
    for case in plan["cases"]:
        selected = [variant for pk in case["page_ids"] for variant in by_page[pk]]
        hosts = sorted({page_rows[pk]["hostname"] for pk in case["page_ids"]})
        stores = sorted({page_rows[pk]["store_id"] for pk in case["page_ids"]})
        independent_sites = len(hosts) >= 2 and len(stores) >= 2
        pairs = []
        for left, right in combinations(selected, 2):
            if left.page_id == right.page_id:
                continue
            try:
                conflicts = hard_conflicts(left, right)
            except (TypeError, ValueError, KeyError):
                conflicts = ["invalid_identity"]
            pairs.append(
                {
                    "left_variant_id": left.pk,
                    "right_variant_id": right.pk,
                    "hard_conflicts": conflicts,
                    "assessment": "hard_conflict"
                    if conflicts
                    else "insufficient_evidence"
                    if reports[left.pk]["blockers"] or reports[right.pk]["blockers"]
                    else "ready_for_human_review",
                }
            )
        blockers = sorted(
            {
                f"variant:{variant.pk}:{code}"
                for variant in selected
                for code in reports[variant.pk]["blockers"]
            }
        )
        if not independent_sites:
            blockers.append("fewer_than_two_distinct_hostnames_and_stores")
        has_conflict = any(pair["hard_conflicts"] for pair in pairs)
        if has_conflict:
            blockers.append("cross_page_identity_conflict")
        source_conflicts = [
            {
                "variant_id": variant.pk,
                "fields": [
                    field["key"]
                    for field in reports[variant.pk]["fields"]
                    if field["status"] == "conflict"
                ],
            }
            for variant in selected
            if any(field["status"] == "conflict" for field in reports[variant.pk]["fields"])
        ]
        if source_conflicts:
            blockers.append("source_identity_conflict")
        field_status_counts = dict(
            Counter(
                field["status"]
                for variant in selected
                for field in reports[variant.pk]["fields"]
                if field["required_for_reference"]
            )
        )
        assessment = (
            "hard_conflict"
            if has_conflict or source_conflicts
            else "insufficient_evidence"
            if blockers
            else "ready_for_human_review"
        )
        cases.append(
            {
                **case,
                "pages": [page_rows[pk] for pk in case["page_ids"]],
                "variants": [reports[v.pk] for v in selected],
                "pairs": pairs,
                "hostnames": hosts,
                "store_ids": stores,
                "independent_site_count": min(len(hosts), len(stores)),
                "distinct_sites_and_stores": independent_sites,
                "assessment": assessment,
                "source_identity_conflicts": source_conflicts,
                "field_status_counts": field_status_counts,
                "blockers": blockers,
                "human_approved": False,
            }
        )
    offers = [offer for report in reports.values() for offer in report["offers"]]
    counts = {
        "cases": len(cases),
        "candidate_cases": sum(case["kind"] == "candidate" for case in cases),
        "conflict_control_cases": sum(case["kind"] == "conflict_control" for case in cases),
        "pages": len(pages),
        "variants": len(variants),
        "offers": len(offers),
        "stored_terms_eligible_offers": sum(offer["stored_terms_eligible"] for offer in offers),
        "evidence_complete_offers": sum(offer["evidence_complete"] for offer in offers),
        "approved_count": 0,
        "ready_for_human_review": sum(
            case["assessment"] == "ready_for_human_review" for case in cases
        ),
        "assessments": dict(Counter(case["assessment"] for case in cases)),
        "recorded_human_decisions": sum(
            len(report["human_decisions"]) for report in reports.values()
        ),
    }
    return {
        "schema_version": 1,
        "label": plan["label"],
        "generated_at": now.isoformat(),
        "assessment": "machine_only",
        "required_identity_fields": list(REQUIRED_FIELDS),
        "price_max_age_hours": settings.PRICE_MAX_AGE_HOURS,
        "counts": counts,
        "cases": cases,
        "warnings": [
            "Machine evidence review is not a human approval or a training label.",
            "Distinct hostnames and stores are a minimum check, not proof of independent ownership.",
            "Stored price filter eligibility does not certify source evidence or publishable matching.",
            "Unknown fields and unreconciled historical defaults remain unresolved.",
        ],
    }
