import json
from types import SimpleNamespace

import pytest

from ingestion.approved_identity_mapping import (
    approved_identity_claims,
    approved_mapping_field,
    normalize_source_label,
    normalized_mapped_claim,
    recognized_identity_label,
)
from ingestion.crawlers import JSONLDCrawler
from ingestion.retailers import FarnaaCrawler


def config(category, label, field):
    return {"identity_label_map": {category: {normalize_source_label(label): {"field": field}}}}


def test_approved_mappings_are_category_specific_and_cannot_override_known_labels():
    settings = config("phone", "Merchant memory (GB)", "storage_gb")
    assert approved_mapping_field(settings, "phone", " MERCHANT MEMORY (gb): ") == "storage_gb"
    assert approved_mapping_field(settings, "laptop", "Merchant memory (GB)") is None
    assert approved_mapping_field(config("phone", "mystery", "ram"), "phone", "mystery") is None
    assert recognized_identity_label("phone", "حافظه داخلی")
    assert recognized_identity_label("phone", "Storage (GB)")
    assert (
        approved_identity_claims(
            "phone", {"حافظه داخلی": "256 GB"}, config("phone", "حافظه داخلی", "ram_gb"), "spec"
        )
        == []
    )
    claims = approved_identity_claims("phone", {"Merchant memory (GB)": "256"}, settings, "spec")
    assert claims[0]["value"] == 256 and claims[0]["raw"] == "256"
    assert claims[0]["raw_label"] == "Merchant memory (GB)"


@pytest.mark.parametrize(
    "label,raw,field",
    [
        ("Mystery memory", "256", "storage_gb"),
        ("Mystery memory (GB)", "1 TB", "storage_gb"),
        ("Mystery memory (Hz)", "256", "storage_gb"),
        ("Mystery package", "probably standard", "package"),
        ("Mystery registration", "registered or not registered", "registration"),
        ("Mystery barcode", "1234", "gtin"),
        ("Mystery RAM", True, "ram_gb"),
    ],
)
def test_mapped_raw_fields_reject_unknown_units_and_ambiguous_values(label, raw, field):
    assert normalized_mapped_claim("phone", label, raw, field, "spec") is None


def test_explicit_units_are_parsed_using_existing_exact_contract():
    assert (
        normalized_mapped_claim("phone", "unknown label", "2 TB", "storage_gb", "spec")["value"]
        == 2048
    )
    assert normalized_mapped_claim("phone", "storage_gb", 256, "storage_gb", "spec")["value"] == 256
    assert (
        normalized_mapped_claim("phone", "package style", "بسته استاندارد", "package", "spec")[
            "value"
        ]
        == "standard"
    )
    assert normalized_mapped_claim("audio", "noise mode", "ندارد", "anc", "spec")["value"] is False


def test_generic_mapping_only_applies_to_selected_product_and_offer_rows():
    properties = [{"name": "Merchant Memory (GB)", "value": 128}]
    settings = config("phone", "Merchant Memory (GB)", "storage_gb")
    product = {
        "@type": "Product",
        "sku": "one",
        "name": "Phone one",
        "brand": "nova",
        "model": "one",
        "additionalProperty": properties,
    }
    offer = {"@type": "Offer", "price": 1200000, "priceCurrency": "IRT"}

    def parse(node):
        crawler = JSONLDCrawler(SimpleNamespace(config=settings))
        return next(
            crawler.parse_html(
                f'<script type="application/ld+json">{json.dumps(node)}</script>',
                "https://shop.example/product/one",
                {"category": "phone"},
            )
        )

    single = parse({**product, "offers": offer})["variants"][0]
    assert any(
        claim["field"] == "storage_gb" and claim.get("approved_mapping")
        for claim in single["_selected_identity"]
    )
    multiple = parse(
        {
            **product,
            "offers": [
                {
                    **offer,
                    "@id": "#first-offer",
                    "additionalProperty": [{"name": "Merchant Memory (GB)", "value": 256}],
                },
                {**offer, "@id": "#second-offer", "price": 1300000},
            ],
        }
    )["variants"]
    claims = [
        claim
        for variant in multiple
        for claim in variant.get("_selected_identity", [])
        if claim.get("approved_mapping")
    ]
    assert [claim["value"] for claim in claims] == [256]
    assert not any(claim["value"] == 128 for claim in claims)


def test_retailer_retains_single_selected_properties_without_group_leakage():
    settings = config("television", "Merchant Panel", "panel")
    crawler = FarnaaCrawler(SimpleNamespace(config=settings, adapter="farnaa"))
    properties = [
        {"label": "Merchant Panel", "value": "IPS", "source": "dom.specification-item[0]"}
    ]
    item = {"external_id": "one", "price": 1500000, "currency": "IRT"}

    def record(items):
        return crawler.record(
            url="https://farnaa.com/product/123/example",
            external_id="123",
            title="TV one",
            brand="Example",
            model="one",
            category="television",
            properties=properties,
            image="",
            variants=items,
            evidence={},
        )

    one = record([dict(item)])["variants"][0]
    claim = next(claim for claim in one["_selected_identity"] if claim.get("approved_mapping"))
    assert claim["value"] == "ips" and claim["raw"] == "IPS"
    assert one["_selected_properties"][0]["raw_label"] == "Merchant Panel"
    group = record([dict(item), {**item, "external_id": "two"}])["variants"]
    assert all("_selected_properties" not in variant for variant in group)
    assert not any(
        claim.get("approved_mapping")
        for variant in group
        for claim in variant.get("_selected_identity", [])
    )
