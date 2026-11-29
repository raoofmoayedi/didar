"""Attach manufacturer identity to one selected Apple laptop offer."""

import re

from catalog.macbook import apple_retail_part, macbook_title_facts
from catalog.profiles import normalize_brand, normalize_text


def selected_macbook_facts(item):
    """Read the selected title, or a description corroborated by its retail part."""
    entity = item.get("_selected_entity") or {}
    if not isinstance(entity, dict):
        return {}, "", ""
    title = entity.get("title", "")
    if not isinstance(title, str):
        return {}, "", ""
    facts = macbook_title_facts(title)
    if facts:
        return facts, "schema.product.name", title
    part = apple_retail_part(entity.get("model"))
    if not part or entity.get("model_source") != "schema.product.model":
        return {}, "", ""
    if not re.search(rf"(?<![a-z0-9]){re.escape(part)}(?![a-z0-9/])", normalize_text(title)):
        return {}, "", ""
    blocks = item.get("_selected_text")
    if not isinstance(blocks, list):
        return {}, "", ""
    descriptions = [
        block.get("text", "")
        for block in blocks
        if isinstance(block, dict) and block.get("source") == "schema.product.description"
    ]
    if len(descriptions) != 1 or not isinstance(descriptions[0], str):
        return {}, "", ""
    evidence_text = title + " " + descriptions[0]
    facts = macbook_title_facts(evidence_text, repeated_capacities=True)
    if facts.get("part_number") != part or not {"ram_gb", "storage_gb"} <= facts.keys():
        return {}, "", ""
    return facts, "schema.product.description", evidence_text


def materialize_macbook_identity(record, item, category):
    if category != "laptop" or normalize_brand(item.get("brand")) != "apple":
        return
    entity = item.get("_selected_entity") or {}
    if not isinstance(entity, dict):
        return
    if item.get("_model_evidence", {}).get("kind") in {
        "selected_title_part",
        "selected_description_part",
    }:
        return
    if entity.get("unresolved_options") or entity.get("source") != "schema.product":
        return
    title = entity.get("title")
    if not title or normalize_text(title) != normalize_text(item.get("title")):
        return
    facts, evidence_source, evidence_text = selected_macbook_facts(item)
    if not facts:
        return
    schema = record.get("_jsonld") or {}
    if not isinstance(schema, dict):
        return
    brand = entity.get("brand")
    if not brand and schema.get("@type") == "ProductGroup":
        parent_brand = schema.get("brand")
        brand = parent_brand.get("name") if isinstance(parent_brand, dict) else parent_brand
    if normalize_brand(brand) != "apple":
        return

    part = facts["part_number"]
    claims = item.get("_selected_identity") or []
    sku = normalize_text(schema.get("sku"))
    mpn = normalize_text(schema.get("mpn"))
    model = normalize_text(item.get("model"))
    internal_mpn = (
        sku
        and sku == mpn == model
        and not apple_retail_part(sku)
        and item.get("_model_evidence", {}).get("kind") == "mpn"
    )
    if model and model != part and not internal_mpn:
        return
    item["_selected_identity"] = [
        claim
        for claim in claims
        if not (
            internal_mpn
            and claim.get("field") == "part_number"
            and claim.get("source") == "schema.product.mpn"
            and normalize_text(claim.get("value", claim.get("raw"))) == sku
        )
    ]
    item["_selected_identity"].extend(
        {"field": field, "raw": evidence_text, "value": value, "source": evidence_source}
        for field, value in facts.items()
    )
    item["model"] = part
    item["_model_evidence"] = {
        "kind": "selected_title_part"
        if evidence_source == "schema.product.name"
        else "selected_description_part",
        "value": part,
        "source": evidence_source,
    }
    item["_selected_entity"] = {
        **entity,
        "brand": brand,
        "brand_source": entity.get("brand_source") or "schema.productGroup.brand",
        "model": part,
        "model_source": evidence_source
        if evidence_source == "schema.product.name"
        else entity["model_source"],
    }
