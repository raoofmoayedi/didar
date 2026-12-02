"""Reconstruct selected watch facts from saved retailer observations, not guesses."""

import json

from catalog.profiles import UNKNOWN, normalize_brand, normalize_text

from .identity_evidence import property_claims, title_claims
from .public_product_evidence import bounded_property_rows

WATCH_EVIDENCE_ADAPTERS = {"technolife", "farnaa", "jsonld"}
WATCH_FIELDS = {"case_mm", "case_material", "connectivity"}


def materialize_watch_identity(record, item, source):
    if source.adapter not in WATCH_EVIDENCE_ADAPTERS:
        return
    entity = item.get("_selected_entity") or {}
    if not isinstance(entity, dict) or entity.get("unresolved_options"):
        return
    variants = record.get("variants", [record])
    retailer = record.get("_retailer_evidence") or {}
    selected_rows = list(item.get("_selected_properties") or [])
    if source.adapter in {"technolife", "farnaa"} and isinstance(retailer, dict):
        from .retailers import canonical_model

        # This is the same selected scope used by the retailer adapters: a
        # singleton SKU, or explicitly proven color-only options on one device.
        singleton = len(variants) == 1 and item.get("external_id") != "unavailable"
        color_only = (
            retailer.get("shared_color_entity") is True
            and entity.get("scope") == "product_color_options"
            and item.get("_color_evidence", {}).get("status") == "observed"
        )
        brand = normalize_brand(item.get("brand", record.get("brand")))
        model = normalize_text(item.get("model", record.get("model")))
        raw_model = retailer.get("model")
        if (
            (singleton or color_only)
            and raw_model
            and brand not in UNKNOWN
            and model not in UNKNOWN
            and canonical_model(raw_model, brand, "watch") == model
        ):
            if not entity and singleton:
                entity = {
                    "brand": brand,
                    "model": model,
                    "source": retailer.get("model_source") or "retailer.product",
                }
                item["_selected_entity"] = entity
            if (
                normalize_brand(entity.get("brand")) == brand
                and normalize_text(entity.get("model")) == model
            ):
                rows = retailer.get("properties") or []
                if isinstance(rows, dict):
                    rows = [{"label": label, "value": value} for label, value in rows.items()]
                for row in rows:
                    if isinstance(row, dict) and isinstance(row.get("label"), str):
                        selected_rows.append(
                            {
                                "label": row["label"],
                                "value": row.get("value"),
                                "source": row.get("source")
                                or f"retailer.properties.{row['label']}",
                            }
                        )
    if not entity.get("source") or not entity.get("brand") or not entity.get("model"):
        return
    # Preserve the existing selected entity. Only a matching source title and
    # observed property rows can supply missing fields; do not use sibling data.
    if normalize_brand(entity["brand"]) != normalize_brand(
        item.get("brand", record.get("brand"))
    ) or normalize_text(entity["model"]) != normalize_text(item.get("model", record.get("model"))):
        return
    title = item.get("title") or record.get("title", "")
    if entity.get("title") and normalize_text(entity["title"]) != normalize_text(title):
        return
    rows = bounded_property_rows(
        [
            row
            for row in selected_rows
            if isinstance(row, dict) and isinstance(row.get("label"), str)
        ]
    )
    claims = [
        *title_claims("watch", title, "selected.watch.title"),
        *property_claims(rows, "selected.watch.properties", category="watch"),
    ]
    existing = item.get("_selected_identity") or []
    if not isinstance(existing, list):
        return
    keys = {json.dumps(claim, sort_keys=True, ensure_ascii=False) for claim in existing}
    added = []
    for claim in claims:
        if claim.get("field") not in WATCH_FIELDS:
            continue
        key = json.dumps(claim, sort_keys=True, ensure_ascii=False)
        if key not in keys:
            keys.add(key)
            added.append(claim)
    if added:
        item["_selected_identity"] = [*existing, *added]
