"""Catalog coverage and stable SKU identity across realistic JSON-LD shapes."""

import copy
import json
from types import SimpleNamespace

import pytest

from catalog.models import Category, Source, Store
from ingestion.crawlers import JSONLDCrawler
from ingestion.services import ingest_record

URL = "https://shop.example/products/group"
DEFAULTS = {
    "category": "phone",
    "attributes": {"package": "standard"},
    "registration": "registered",
}
MAPPING = {"Capacity": "storage_gb", "RAM": "ram_gb"}


def offer(price=10000000, **fields):
    return {
        "@type": "Offer",
        "price": price,
        "priceCurrency": "IRT",
        "availability": "https://schema.org/InStock",
        "itemCondition": "https://schema.org/NewCondition",
        **fields,
    }


def sku(code, capacity=128, **fields):
    return {
        "@type": "Product",
        "sku": code,
        "name": f"Phone {code}",
        "brand": "NOVA",
        "model": "N1",
        "additionalProperty": [{"name": "Capacity", "value": capacity}],
        "offers": offer(),
        **fields,
    }


def parse(data, *, defaults=None, suffix="", mime="application/ld+json"):
    crawler = JSONLDCrawler(SimpleNamespace(config={}))
    html = f'<script type="{mime}">{json.dumps(data)}</script>' + suffix
    records = list(
        crawler.parse_html(html, URL, DEFAULTS if defaults is None else defaults, MAPPING)
    )
    return records, crawler.errors


def all_variants(records):
    return [variant for record in records for variant in record["variants"]]


@pytest.mark.parametrize("suffix", [" عنوان محصول % %", "%invalid"])
def test_malformed_schema_product_url_uses_the_fetched_page(suffix):
    declared = URL + suffix
    records, errors = parse(sku("one", url=declared))
    assert not errors
    assert records[0]["url"] == URL
    assert records[0]["external_id"] == "one"
    assert records[0]["_jsonld"]["url"] == declared


def test_malformed_cross_origin_schema_url_is_rejected():
    records, errors = parse(sku("one", url="https://other.example/product/title %"))
    assert not records
    assert any("Malformed product URL" in error["error"] for error in errors)


def test_breadcrumb_labels_do_not_conflict_with_product_page_url():
    records, errors = parse(
        {
            "@graph": [
                {"@type": "WebPage", "@id": URL, "name": "Phone one | Store"},
                {
                    "@type": "BreadcrumbList",
                    "itemListElement": [
                        {"@type": "ListItem", "position": 1, "item": {"@id": URL, "name": "Phone one"}}
                    ],
                },
                sku("one", **{"@id": URL + "#product", "url": URL}),
            ],
        }
    )
    assert not errors
    assert records[0]["url"] == URL
    assert all_variants(records)[0]["price"] == 10_000_000


def test_product_brand_accepts_a_single_schema_brand_in_an_array():
    records, errors = parse(sku("one", brand=[{"@type": "Brand", "name": "NOVA"}]))
    assert not errors
    assert records[0]["brand"] == "NOVA"
    assert all_variants(records)[0]["brand"] == "NOVA"


def test_nested_group_and_reference_nodes_preserve_all_child_identities():
    data = {
        "@graph": [
            {
                "@id": "#family",
                "@type": "ProductGroup",
                "productGroupID": "family",
                "name": "Phones",
                "brand": {"@id": "#brand"},
                "model": "Parent",
                "hasVariant": [{"@id": "#128"}, {"@id": "#nested"}],
            },
            {"@id": "#brand", "@type": "Brand", "name": "Parent brand"},
            {"@id": "#128", **sku("128", model="Actual 128")},
            {
                "@id": "#nested",
                "@type": "ProductGroup",
                "name": "Nested",
                "hasVariant": [sku("256", 256, brand="Other brand", model="Actual 256")],
            },
            {"@id": "#128"},
        ]
    }
    records, errors = parse(data)
    assert not errors
    assert len(records) == 1
    variants = all_variants(records)
    assert [(v["model"], v["brand"], v["attributes"]["storage_gb"]) for v in variants] == [
        ("Actual 128", "NOVA", 128),
        ("Actual 256", "Other brand", 256),
    ]


def test_embedded_main_entity_and_reverse_is_variant_of_are_discovered():
    group = {
        "@id": "#group",
        "@type": "ProductGroup",
        "name": "Reverse group",
        "model": "N1",
        "brand": "NOVA",
    }
    data = {
        "@type": "WebPage",
        "mainEntity": group,
        "@graph": [
            sku("one", isVariantOf={"@id": "#group"}),
            sku("two", 256, isVariantOf={"@id": "#group"}),
        ],
    }
    records, errors = parse(data)
    assert not errors
    assert len(records) == 1
    assert len(records[0]["variants"]) == 2


def test_child_truth_overrides_parent_and_defaults_but_configured_category_maps_vendor_taxonomy():
    child = sku("child", 128, model="Actual", brand="Actual brand", category="Vendor mobile phones")
    data = {
        "@type": "ProductGroup",
        "name": "Group",
        "model": "Parent",
        "brand": "Parent brand",
        "additionalProperty": [{"name": "Capacity", "value": 512}],
        "hasVariant": [child],
    }
    defaults = {
        **DEFAULTS,
        "model": "Configured stale model",
        "brand": "Configured stale brand",
        "attributes": {"storage_gb": 1024, "ram_gb": 8, "package": "standard"},
    }
    variants = all_variants(parse(data, defaults=defaults)[0])
    assert variants[0]["model"] == "Actual"
    assert variants[0]["brand"] == "Actual brand"
    assert variants[0]["category"] == "phone"
    assert variants[0]["attributes"] == {"storage_gb": 128, "ram_gb": 8, "package": "standard"}


def test_group_default_color_and_image_do_not_certify_unobserved_child():
    data = {
        "@type": "ProductGroup",
        "name": "Group",
        "color": "Blue",
        "image": "/hero-blue.jpg",
        "additionalProperty": [{"name": "Color", "value": "Blue"}],
        "hasVariant": [sku("unknown"), sku("red", color="Red", image="/red.jpg")],
    }
    defaults = {**DEFAULTS, "color": "Black", "attributes": {"colorway": "Black"}}
    records, errors = parse(data, defaults=defaults)
    assert not errors
    unknown, red = all_variants(records)
    assert unknown["color"] == "" and unknown["image_url"].endswith("hero-blue.jpg")
    assert not unknown.get("_image_color_confirmed")
    assert not unknown["_color_evidence"]["observations"]
    assert "Color" not in records[0]["attributes"] and "colorway" not in unknown["attributes"]
    assert red["color"] == "قرمز" and red["image_url"].endswith("red.jpg")
    assert red["_image_color_confirmed"]


def test_selected_offer_property_disambiguates_anonymous_offers_and_owns_its_picture():
    records, errors = parse(
        sku(
            "one",
            image="/generic.jpg",
            offers=[
                offer(
                    price=11000000,
                    additionalProperty=[{"name": "رنگ", "value": "Blue"}],
                    image="/blue.jpg",
                ),
                offer(
                    price=12000000,
                    additionalProperty=[{"name": "رنگ", "value": "قرمز"}],
                    image="/red.jpg",
                ),
            ],
        )
    )
    assert not errors
    blue, red = all_variants(records)
    assert blue["external_id"] != red["external_id"]
    assert (blue["color"], blue["price"], blue["image_url"]) == (
        "آبی",
        11000000,
        "https://shop.example/blue.jpg",
    )
    assert (red["color"], red["price"], red["image_url"]) == (
        "قرمز",
        12000000,
        "https://shop.example/red.jpg",
    )
    assert blue["_image_color_confirmed"] and red["_image_color_confirmed"]
    assert blue["_color_evidence"]["observations"][0]["raw"] == "Blue"


def test_contradictory_product_and_offer_color_stays_unknown():
    records, errors = parse(
        sku("one", color="Black", image="/black.jpg", offers=offer(color="Red", image="/red.jpg"))
    )
    assert not errors
    variant = all_variants(records)[0]
    assert variant["color"] == ""
    assert variant["_color_evidence"]["status"] == "conflict"
    assert {entry["normalized"] for entry in variant["_color_evidence"]["observations"]} == {
        "مشکی",
        "قرمز",
    }
    assert not variant.get("_image_color_confirmed")


def test_equivalent_explicit_color_labels_and_shared_different_color_photo():
    records, errors = parse(
        {
            "@type": "ProductGroup",
            "name": "Group",
            "hasVariant": [
                sku("one", color="Black", image="/shared.jpg", offers=offer(color="مشکی")),
                sku("two", color="Red", image="/shared.jpg"),
            ],
        }
    )
    assert not errors
    black, red = all_variants(records)
    assert black["color"] == "مشکی" and red["color"] == "قرمز"
    assert not black.get("_image_color_confirmed") and not red.get("_image_color_confirmed")
    assert black["_image_evidence"]["status"] == "shared_across_colors"


def test_direct_multiple_color_choices_do_not_assign_default_color():
    records, errors = parse(sku("one", color=["Red", "Black"], image="/generic.jpg"))
    assert not errors
    variant = all_variants(records)[0]
    assert variant["color"] == ""
    assert not variant.get("_image_color_confirmed")


@pytest.mark.django_db
def test_clothing_color_and_image_evidence_stays_with_each_ingested_child():
    from matching.evidence import evidence_snapshot_for_variant

    Category.objects.create(slug="clothing", name="پوشاک")
    store = Store.objects.create(name="Store", slug="jsonld-clothing")
    source = Source.objects.create(
        store=store, key="jsonld-clothing", base_url="https://shop.example"
    )
    data = {
        "@type": "ProductGroup",
        "name": "Shirt group",
        "color": "White",
        "image": "/white.jpg",
        "hasVariant": [
            sku("unknown"),
            sku(
                "black", color="Black", image="/black.jpg", size="EU 42", offers=offer(color="مشکی")
            ),
        ],
    }
    records, errors = parse(data, defaults={"category": "clothing"})
    assert not errors
    unknown, black = ingest_record(source, records[0])
    assert unknown.offers.get().color == ""
    assert not unknown.image_color_confirmed
    assert "colorway" not in unknown.attributes
    assert black.offers.get().color == "مشکی"
    assert black.attributes["colorway"] == "مشکی"
    assert black.image_color_confirmed
    evidence = evidence_snapshot_for_variant(black)
    assert evidence["status"] == "linked"
    assert {claim["raw"] for claim in evidence["item"]["_color_evidence"]["observations"]} == {
        "Black",
        "مشکی",
    }


def test_unresolved_child_does_not_drop_valid_sibling():
    records, errors = parse(
        {
            "@type": "ProductGroup",
            "name": "Group",
            "hasVariant": [{"@id": "#missing"}, sku("valid")],
        }
    )
    assert len(all_variants(records)) == 1
    assert any("Unresolved" in error["error"] for error in errors)


def test_malformed_block_is_visible_when_another_block_is_valid():
    records, errors = parse(
        sku("valid"), suffix='<script type="application/ld+json">{not json}</script>'
    )
    assert len(all_variants(records)) == 1
    assert any(error["scope"] == "jsonld_block" for error in errors)


def test_bad_product_or_child_does_not_abort_independent_products():
    bad = sku(
        "bad",
        additionalProperty=[{"name": "Capacity", "value": 128}, {"name": "Capacity", "value": 256}],
    )
    records, errors = parse([bad, sku("good")])
    assert len(records) == 1 and records[0]["external_id"] == "good"
    assert errors
    records, errors = parse(
        {"@type": "ProductGroup", "name": "Group", "hasVariant": [bad, sku("good")]}
    )
    assert len(all_variants(records)) == 1
    assert errors


def test_cycle_is_reported_without_losing_reachable_leaf():
    data = {
        "@graph": [
            {
                "@id": "#group",
                "@type": "ProductGroup",
                "name": "Group",
                "hasVariant": [{"@id": "#group"}, sku("good")],
            }
        ]
    }
    records, errors = parse(data)
    assert len(all_variants(records)) == 1
    assert any("Cyclic" in error["error"] for error in errors)


def test_disconnected_cycle_is_reported_even_when_another_root_is_valid():
    data = [
        sku("independent"),
        {
            "@id": "#cycle",
            "@type": "ProductGroup",
            "name": "Cycle",
            "hasVariant": [{"@id": "#cycle"}, sku("reachable")],
        },
    ]
    records, errors = parse(data)
    assert {v["title"] for v in all_variants(records)} == {"Phone independent", "Phone reachable"}
    assert len(all_variants(records)) == 2
    assert any("Cyclic" in error["error"] for error in errors)


def test_split_graph_definitions_combine_all_referenced_variants():
    data = {
        "@graph": [
            {
                "@id": "#group",
                "@type": "ProductGroup",
                "name": "Group",
                "hasVariant": [{"@id": "#one"}],
            },
            {"@id": "#group", "hasVariant": [{"@id": "#two"}]},
            {"@id": "#one", **sku("one")},
            {"@id": "#two", **sku("two", 256)},
        ]
    }
    records, errors = parse(data)
    assert not errors
    assert len(records) == 1
    assert len(all_variants(records)) == 2


def test_offer_ids_distinguish_payment_seller_and_warranty_and_ignore_price_order_availability():
    cash = offer(
        name="Cash",
        sku="same-product-sku",
        seller={"name": "A"},
        warranty={"durationOfWarranty": {"value": 18, "unitText": "months"}},
    )
    installment = offer(
        500000, name="Monthly installment", sku="same-product-sku", seller={"name": "A"}
    )
    other_seller = offer(11000000, name="Cash", sku="same-product-sku", seller={"name": "B"})
    data = sku("product", offers=[cash, installment, other_seller])
    before, errors = parse(data)
    assert not errors
    first = all_variants(before)
    assert len(first) == len({v["external_id"] for v in first}) == 3
    assert {v["price_kind"] for v in first} == {"cash", "installment"}
    changed = copy.deepcopy(data)
    changed["offers"].reverse()
    for entry in changed["offers"]:
        entry["price"] += 100
        entry["availability"] = "https://schema.org/OutOfStock"
    after, errors = parse(changed)
    assert not errors
    assert {v["external_id"] for v in all_variants(after)} == {v["external_id"] for v in first}
    assert "18 months" in {v["warranty"] for v in first}


def test_adding_second_offer_does_not_rename_existing_offer():
    one = sku("product", offers=offer(name="Cash"))
    two = copy.deepcopy(one)
    two["offers"] = [two["offers"], offer(100000, name="Installment")]
    first_id = all_variants(parse(one)[0])[0]["external_id"]
    assert first_id in {v["external_id"] for v in all_variants(parse(two)[0])}


def test_indistinguishable_conflicting_offers_are_quarantined_with_diagnostic():
    ambiguous = sku("ambiguous", offers=[offer(100), offer(200)])
    data = {"@type": "ProductGroup", "name": "Group", "hasVariant": [ambiguous, sku("good")]}
    records, errors = parse(data)
    assert len(all_variants(records)) == 1
    assert all_variants(records)[0]["title"] == "Phone good"
    assert any("stable identifiers" in error["error"] for error in errors)


def test_price_specifications_keep_actual_cash_price_and_do_not_promote_list_price():
    data = sku(
        "prices",
        offers={
            "@type": "Offer",
            "price": None,
            "availability": "InStock",
            "priceSpecification": [
                {
                    "@type": "UnitPriceSpecification",
                    "price": 12000000,
                    "priceCurrency": "IRT",
                    "priceType": "https://schema.org/StrikethroughPrice",
                },
                {"@type": "UnitPriceSpecification", "price": 10000000, "priceCurrency": "IRT"},
            ],
        },
    )
    variants = all_variants(parse(data)[0])
    assert {(v["price_kind"], v["price"]) for v in variants} == {
        ("unknown", 12000000),
        ("cash", 10000000),
    }


@pytest.mark.parametrize(
    "terms",
    [
        {
            "priceSpecification": {
                "@type": "UnitPriceSpecification",
                "billingDuration": "P1M",
                "price": 600000,
            }
        },
        {"priceSpecification": {"@type": "UnitPriceSpecification", "name": "Monthly installment"}},
        {"billingDuration": "P1M"},
    ],
)
def test_direct_price_retains_installment_terms_from_price_specification(terms):
    records, errors = parse(sku("monthly", offers=offer(500000, **terms)))
    assert not errors
    variants = all_variants(records)
    assert len(variants) == 1
    assert variants[0]["price"] == 500000
    assert variants[0]["price_kind"] == "installment"


def test_direct_discounted_cash_price_is_not_replaced_by_list_price():
    records, errors = parse(
        sku(
            "discounted",
            offers=offer(
                10000000,
                priceSpecification={
                    "@type": "UnitPriceSpecification",
                    "price": 12000000,
                    "priceType": "https://schema.org/StrikethroughPrice",
                },
            ),
        )
    )
    assert not errors
    assert [(v["price_kind"], v["price"]) for v in all_variants(records)] == [("cash", 10000000)]


def test_aggregate_offer_expands_children_but_never_uses_low_price():
    records, errors = parse(
        sku(
            "range",
            offers={
                "@type": "AggregateOffer",
                "lowPrice": 1,
                "offers": [
                    offer(100, name="New"),
                    offer(80, name="Used", itemCondition="UsedCondition"),
                ],
            },
        )
    )
    assert not errors
    assert {v["price"] for v in all_variants(records)} == {80, 100}
    variants = all_variants(
        parse(sku("range-only", offers={"@type": "AggregateOffer", "lowPrice": 1}))[0]
    )
    assert variants[0]["price"] is None


def test_missing_skus_use_unique_explicit_attributes_stably_when_new_sibling_appears():
    first, second = sku("unused", 128), sku("unused2", 256)
    del first["sku"]
    del second["sku"]
    one = {"@type": "ProductGroup", "name": "Group", "hasVariant": [first]}
    first_id = all_variants(parse(one)[0])[0]["external_id"]
    two = {**one, "hasVariant": [second, first]}
    variants = all_variants(parse(two)[0])
    assert len({v["external_id"] for v in variants}) == 2
    assert first_id in {v["external_id"] for v in variants}


def test_conflicting_duplicate_sku_does_not_collapse_different_capacities():
    records, errors = parse(
        {
            "@type": "ProductGroup",
            "name": "Group",
            "hasVariant": [sku("same", 128), sku("same", 256), sku("good", 512)],
        }
    )
    assert len(all_variants(records)) == 1
    assert all_variants(records)[0]["attributes"]["storage_gb"] == 512
    assert any("technical identities" in error["error"] for error in errors)


def test_quantitative_values_and_property_references_preserve_capacity_units():
    data = {
        "@graph": [
            sku("one", additionalProperty=[{"@id": "#capacity"}]),
            {
                "@id": "#capacity",
                "@type": "PropertyValue",
                "propertyID": "Capacity",
                "value": {"@type": "QuantitativeValue", "value": 1, "unitText": "TB"},
            },
        ]
    }
    records, errors = parse(data)
    assert not errors
    assert all_variants(records)[0]["attributes"]["storage_gb"] == "1 TB"


def test_property_value_unit_codes_and_direct_quantities_certify_exact_fields():
    data = sku(
        "one",
        additionalProperty=[
            {"name": "Capacity", "value": 128, "unitCode": "E34"},
            {"name": "RAM", "value": 8, "unitText": "GB"},
        ],
        storage_gb={"@type": "QuantitativeValue", "value": 128, "unitCode": "E34"},
    )
    records, errors = parse(data)
    assert not errors
    item = all_variants(records)[0]
    assert item["attributes"]["storage_gb"] == "128 GB"
    assert item["attributes"]["ram_gb"] == "8 GB"
    assert any(
        row["raw_label"] == "Capacity" and row["value"] == "128 GB"
        for row in item["_selected_properties"]
    )
    assert any(
        claim["field"] == "storage_gb"
        and claim["raw"] == "128 GB"
        and claim["source"] == "schema.product.storage_gb"
        for claim in item["_selected_identity"]
    )
    assert records[0]["_parser_version"] == "jsonld-3"


def test_conflicting_explicit_quantity_units_are_not_interpreted_as_one_capacity():
    bad = sku(
        "bad",
        additionalProperty=[
            {"name": "Capacity", "value": 128, "unitCode": "E34", "unitText": "TB"}
        ],
    )
    records, errors = parse([bad, sku("good")])
    assert [record["external_id"] for record in records] == ["good"]
    assert any("Conflicting units" in error["error"] for error in errors)


@pytest.mark.parametrize(
    "field,left,right",
    [
        ("registration", "registered", "unregistered"),
        ("storage_gb", 128, 256),
        ("gtin13", "123", "456"),
    ],
)
def test_conflicting_selected_identity_fields_in_one_reference_are_quarantined(field, left, right):
    first = {"@id": "#duplicate", **sku("ambiguous"), field: left}
    second = {"@id": "#duplicate", "@type": "Product", field: right}
    records, errors = parse({"@graph": [first, second, sku("safe")]})
    assert [record["external_id"] for record in records] == ["safe"]
    assert any("Conflicting definitions" in error["error"] for error in errors)


def test_visible_specs_and_descriptions_require_one_identifiable_product_scope():
    data = sku("one", brand="", model="", description="This is the selected SKU description.")
    suffix = """
      <main><h1>Phone one</h1>
        <section><h2>Technical specifications</h2><table>
          <tr><th>Brand</th><td>NOVA</td></tr>
          <tr><th>Model</th><td>N1</td></tr>
          <tr><th>RAM</th><td>8 GB</td></tr>
          <tr hidden><th>RAM</th><td>256 GB</td></tr>
        </table><dl><dt>network</dt><dd>5g</dd></dl></section>
        <section class="related-products"><h2>Technical specifications</h2>
          <table><tr><th>RAM</th><td>512 GB</td></tr></table>
          <div class="product-description">Unrelated product description.</div>
        </section>
        <table><tr><th>RAM</th><td>1024 GB</td></tr></table>
        <section class="product-description"><p>Selected product first paragraph.</p>
          <p>Selected product second paragraph.</p></section>
      </main>
    """
    records, errors = parse(data, suffix=suffix)
    assert not errors
    item = all_variants(records)[0]
    assert (records[0]["brand"], records[0]["model"]) == ("NOVA", "N1")
    assert item["_selected_entity"]["brand_source"].startswith("html.product.")
    assert item["_selected_entity"]["model_source"].startswith("html.product.")
    assert {claim["raw"] for claim in item["_selected_identity"] if claim["field"] == "ram_gb"} == {
        "8 GB"
    }
    assert any(
        claim["field"] == "network" and claim["raw"] == "5g" for claim in item["_selected_identity"]
    )
    assert [text["text"] for text in item["_selected_text"]] == [
        "This is the selected SKU description.",
        "Selected product first paragraph.\nSelected product second paragraph.",
    ]


@pytest.mark.parametrize("kind", ["group", "multiple", "unresolved", "wrong_sku", "dom_group"])
def test_page_only_evidence_cannot_leak_into_unresolved_or_other_products(kind):
    product = sku("one", description="Unscoped description.")
    suffix = """
      <main><h1>Phone one</h1><section class="specifications">
        <table><tr><th>RAM</th><td>16 GB</td></tr></table>
      </section></main>
    """
    if kind == "group":
        data = {"@type": "ProductGroup", "name": "Phone group", "hasVariant": [product]}
    elif kind == "multiple":
        data = [product, sku("two")]
    elif kind == "unresolved":
        data = product
        suffix = suffix.replace(
            "</main>",
            '<select name="capacity"><option value="128">128</option><option value="256">256</option></select></main>',
        )
    elif kind == "wrong_sku":
        data = product
        suffix = suffix.replace(
            "<main>",
            '<main itemscope itemtype="https://schema.org/Product"><meta itemprop="sku" content="other">',
        )
    else:
        data = product
        suffix = suffix.replace(
            "<main>",
            '<main itemscope itemtype="https://schema.org/ProductGroup"><meta itemprop="sku" content="one">',
        )
    records, errors = parse(data, suffix=suffix)
    assert not errors
    for item in all_variants(records):
        assert not any(
            row["source"].startswith("html.product.") for row in item["_selected_properties"]
        )
        assert not any(claim["field"] == "ram_gb" for claim in item["_selected_identity"])
        assert "_selected_text" not in item
        if kind in {"unresolved", "wrong_sku", "dom_group"}:
            assert item["_selected_entity"]["unresolved_options"] is True


def test_visible_conflicting_model_does_not_certify_the_selected_entity():
    data = sku("one")
    suffix = """
      <main><h1>Phone one</h1><section class="specifications">
        <table><tr><th>Model</th><td>Different model</td></tr></table>
      </section></main>
    """
    records, errors = parse(data, suffix=suffix)
    assert not errors
    item = all_variants(records)[0]
    assert item["model"] == "N1"
    assert not item["_selected_entity"]["model"]
    assert item["_selected_entity"]["unresolved_options"] is True


def test_explicit_microdata_sku_scope_ignores_nested_product_properties():
    suffix = """
      <div itemscope itemtype="https://schema.org/Product"><meta itemprop="sku" content="one">
        <section class="specifications"><table><tr><th>RAM</th><td>8 GB</td></tr></table>
          <div itemscope itemtype="https://schema.org/Product"><meta itemprop="sku" content="other">
            <table><tr><th>RAM</th><td>64 GB</td></tr></table>
          </div>
        </section>
      </div>
    """
    records, errors = parse(sku("one"), suffix=suffix)
    assert not errors
    assert {
        claim["raw"]
        for claim in all_variants(records)[0]["_selected_identity"]
        if claim["field"] == "ram_gb"
    } == {"8 GB"}


def test_offer_labeled_registration_stays_with_its_own_offer():
    data = sku(
        "one",
        offers=[
            offer(
                **{
                    "@id": "#reg",
                    "additionalProperty": [{"name": "registration", "value": "registered"}],
                }
            ),
            offer(
                **{
                    "@id": "#unreg",
                    "additionalProperty": [{"name": "registration", "value": "unregistered"}],
                }
            ),
        ],
    )
    records, errors = parse(data)
    assert not errors
    items = all_variants(records)
    assert len(items) == 2
    assert {
        tuple(
            claim["raw"] for claim in item["_selected_identity"] if claim["field"] == "registration"
        )
        for item in items
    } == {("registered",), ("unregistered",)}


def test_oversized_selected_description_is_not_truncated_into_a_claim():
    records, errors = parse(sku("one", description="selected text " * 500))
    assert not errors
    assert "_selected_text" not in all_variants(records)[0]


@pytest.mark.django_db
def test_scoped_generic_specs_supply_observed_exact_identity_without_defaults():
    from catalog.exact_identity import strict_identity
    from matching.evidence import evidence_snapshot_for_variant, selected_scope_gaps

    Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(
        slug="scoped-specs", name="Scoped specs", website="https://shop.example"
    )
    source = Source.objects.create(
        store=store, key="scoped-specs", base_url=store.website, adapter="jsonld"
    )
    suffix = """
        <main><h1>Phone one</h1><section class="specifications"><dl>
          <dt>RAM</dt><dd>8 GB</dd>
          <dt>network</dt><dd>5g</dd>
          <dt>package</dt><dd>standard</dd>
          <dt>registration</dt><dd>registered</dd>
          <dt>sim_configuration</dt><dd>dual_physical</dd>
        </dl></section></main>
    """
    records, errors = parse(sku("one"), defaults={"category": "phone"}, suffix=suffix)
    assert not errors
    variant = ingest_record(source, records[0])[0]
    exact = strict_identity("phone", variant.brand, variant.model, variant.attributes)
    assert exact.eligible, (exact.missing, exact.errors)
    assert variant.offers.get().registration == "registered"
    linked = evidence_snapshot_for_variant(variant)
    assert linked["status"] == "linked"
    assert not selected_scope_gaps(variant, linked["item"])


def test_default_page_id_does_not_collide_for_multiple_top_level_products():
    records, errors = parse(
        [sku("one"), sku("two", 256)], defaults={**DEFAULTS, "external_id": "configured-page"}
    )
    assert not errors
    assert len({record["external_id"] for record in records}) == 2


def test_configured_page_namespace_is_stable_when_another_root_appears():
    defaults = {**DEFAULTS, "external_id": "configured-page"}
    one, errors = parse(sku("one"), defaults=defaults)
    assert not errors
    two, errors = parse([sku("one"), sku("two", 256)], defaults=defaults)
    assert not errors
    assert one[0]["external_id"] in {record["external_id"] for record in two}


def test_ambiguous_root_ids_are_quarantined_without_losing_distinct_root():
    records, errors = parse([sku("same", 128), sku("same", 256), sku("different", 512)])
    assert [record["external_id"] for record in records] == ["different"]
    assert any("stable page identifiers" in error["error"] for error in errors)


def test_indistinguishable_root_urls_do_not_silently_overwrite_products():
    one, two = sku("one"), sku("two", 256)
    del one["sku"]
    del two["sku"]
    records, errors = parse([one, two])
    assert records == []
    assert any("stable page identifiers" in error["error"] for error in errors)


def test_jsonld_mime_parameters_and_absolute_reference_resolve():
    data = {
        "@graph": [
            {"@type": "ProductGroup", "name": "Group", "hasVariant": [{"@id": URL + "#one"}]},
            {"@id": "#one", **sku("one")},
        ]
    }
    records, errors = parse(data, mime="Application/LD+JSON; charset=utf-8")
    assert not errors and len(all_variants(records)) == 1


@pytest.mark.django_db
def test_ingestion_honors_each_child_brand_model_and_capacity():
    Category.objects.create(slug="phone", name="موبایل")
    store = Store.objects.create(name="Store", slug="jsonld-identity")
    source = Source.objects.create(
        store=store, key="jsonld-identity", base_url="https://shop.example"
    )
    data = {
        "@type": "ProductGroup",
        "name": "Phones",
        "model": "Parent",
        "brand": "Parent",
        "hasVariant": [
            sku("one", model="N1", brand="NOVA"),
            sku("two", 256, model="X2", brand="Other"),
        ],
    }
    record = parse(data)[0][0]
    variants = ingest_record(source, record)
    assert {(v.brand, v.model, v.attributes["storage_gb"]) for v in variants} == {
        ("nova", "n1", 128),
        ("other", "x2", 256),
    }
