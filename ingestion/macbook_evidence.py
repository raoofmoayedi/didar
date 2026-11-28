"""Attach manufacturer identity to one selected Apple laptop offer."""

from catalog.macbook import apple_retail_part, macbook_title_facts
from catalog.profiles import normalize_brand, normalize_text


def materialize_macbook_identity(record, item, category):
    if category != "laptop" or normalize_brand(item.get("brand")) != "apple":
        return
    entity = item.get("_selected_entity") or {}
    if not isinstance(entity, dict):
        return
    if item.get("_model_evidence", {}).get("kind") == "selected_title_part":
        return
    if entity.get("unresolved_options") or entity.get("source") != "schema.product":
        return
    title = entity.get("title")
    if not title or normalize_text(title) != normalize_text(item.get("title")):
        return
    facts = macbook_title_facts(title)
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
        {"field": field, "raw": title, "value": value, "source": "schema.product.name"}
        for field, value in facts.items()
    )
    item["model"] = part
    item["_model_evidence"] = {
        "kind": "selected_title_part",
        "value": part,
        "source": "schema.product.name",
    }
    item["_selected_entity"] = {
        **entity,
        "brand": brand,
        "brand_source": entity.get("brand_source") or "schema.productGroup.brand",
        "model": part,
        "model_source": "schema.product.name",
    }
