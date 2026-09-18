"""Synthetic claims exercise source scoping; fixtures are not live retailer evidence."""

import json
from copy import deepcopy

import pytest
from bs4 import BeautifulSoup

from ingestion.http import CrawlError
from ingestion.retailer_claims import (
    choose_farnaa_product,
    condition_claim,
    explicit_package,
    offer_conditions,
    product_schema,
    stock_claim,
)


@pytest.mark.parametrize(
    "value", [None, True, False, "", "unknown", -1, "-5", 1.5, "NaN", "Infinity", "sNaN", [], {}]
)
def test_invalid_stock_does_not_claim_availability(value):
    assert stock_claim(value) == "unknown"


@pytest.mark.parametrize(
    "value,expected",
    [
        (0, "out_of_stock"),
        ("0", "out_of_stock"),
        (1, "in_stock"),
        ("12", "in_stock"),
        ("۱۲", "in_stock"),
    ],
)
def test_nonnegative_integral_stock_is_observed(value, expected):
    assert stock_claim(value) == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        ("https://schema.org/NewCondition", "new"),
        ("http://schema.org/UsedCondition", "used"),
        ("نو", "new"),
        ("open_box", "open_box"),
        ("https://shop.example/used", ""),
        ("not new", ""),
        (None, ""),
        (True, ""),
    ],
)
def test_only_explicit_supported_condition_tokens_normalize(value, expected):
    assert condition_claim(value) == expected


@pytest.mark.parametrize(
    "title",
    [
        "Phone without standard package",
        "Phone, not a standard retail package",
        "Phone standard package not included",
        "Phone optional standard package",
        "گوشی بدون بسته استاندارد",
        "گوشی فاقد بسته استاندارد",
        "گوشی بسته استاندارد ندارد",
        "گوشی بسته استاندارد نیست",
        "گوشی بسته استاندارد غیر اصلی",
    ],
)
def test_standard_package_negation_or_qualification_is_never_positive(title):
    package, evidence = explicit_package({}, title, "")
    assert package is None
    assert evidence["status"] == "ambiguous"
    assert evidence["observations"][0]["raw"] == title


@pytest.mark.parametrize("title", ["Phone standard retail package", "گوشی بسته استاندارد"])
def test_positive_explicit_standard_package_is_observed(title):
    assert explicit_package({}, title, "")[0] == "standard"


def test_missing_package_is_not_inferred_from_ordinary_product_title():
    assert explicit_package({}, "Phone Galaxy A56", "A56") == (
        None,
        {"status": "missing", "observations": []},
    )


def test_package_property_provenance_and_html_are_preserved():
    rows = [
        {
            "label": "<b>نوع بسته بندی</b>",
            "value": "<span>استاندارد</span>",
            "source": "specification[2]",
        }
    ]
    before = deepcopy(rows)
    package, evidence = explicit_package(rows, "Phone", "")
    assert package == "standard"
    assert evidence["observations"] == [
        {
            "label": rows[0]["label"],
            "raw": rows[0]["value"],
            "source": rows[0]["source"],
            "value": "standard",
        }
    ]
    assert rows == before


def test_bundle_claim_with_standard_property_remains_ambiguous():
    package, evidence = explicit_package({"package": "standard"}, "Phone bundle with charger", "")
    assert package is None
    assert evidence["status"] == "ambiguous"


def test_duplicate_package_properties_do_not_discard_unsupported_claims():
    package, evidence = explicit_package(
        [{"label": "package", "value": "standard"}, {"label": "package", "value": "kit"}],
        "Phone",
        "",
    )
    assert package is None
    assert evidence["status"] == "ambiguous"
    assert len(evidence["observations"]) == 2


def variant(identifier="one", seller=None, price=100, condition=None):
    return {
        "external_id": identifier,
        "marketplace_seller": seller,
        "price": price,
        "condition": condition,
    }


def test_nested_offer_condition_is_bound_to_only_matching_seller():
    variants = [variant(seller="Alpha"), variant("two", "Beta")]
    product = {
        "offers": {
            "@type": "AggregateOffer",
            "offers": [
                {
                    "price": "100",
                    "seller": {"name": "Alpha"},
                    "itemCondition": "https://schema.org/NewCondition",
                },
                {"price": "100", "seller": {"name": "Beta"}},
            ],
        }
    }
    before = deepcopy(product)
    offer_conditions(variants, product, "Phone")
    assert [item["condition"] for item in variants] == ["new", None]
    assert variants[0]["_condition_evidence"]["observations"][0]["source"] == (
        "jsonld.offers.offers[0].itemCondition"
    )
    assert product == before


def test_unconditioned_sibling_prevents_singleton_guess_without_seller_identity():
    variants = [variant()]
    offer_conditions(
        variants,
        {
            "offers": [
                {"price": 100, "itemCondition": "NewCondition"},
                {"price": 200},
            ]
        },
        "Phone",
    )
    assert variants[0]["condition"] is None
    assert variants[0]["_condition_evidence"]["status"] == "missing"


def test_aggregate_condition_does_not_propagate_to_nested_offers():
    variants = [variant()]
    offer_conditions(
        variants,
        {
            "offers": {
                "@type": "AggregateOffer",
                "price": 100,
                "itemCondition": "NewCondition",
                "offers": [{"price": 100}],
            }
        },
        "Phone",
    )
    assert variants[0]["condition"] is None


def test_ambiguous_same_seller_price_does_not_assign_one_offer_to_two_variants():
    variants = [variant(seller="Alpha"), variant("two", "Alpha")]
    offer_conditions(
        variants,
        {
            "offers": {
                "price": 100,
                "seller": {"name": "Alpha"},
                "itemCondition": "NewCondition",
            }
        },
        "Phone",
    )
    assert [item["condition"] for item in variants] == [None, None]


def test_exact_offer_identifier_resolves_equal_price_variants():
    variants = [variant(seller="Alpha"), variant("two", "Alpha")]
    offer_conditions(
        variants,
        {
            "offers": {
                "@id": "two",
                "price": 100,
                "seller": {"name": "Alpha"},
                "itemCondition": "NewCondition",
            }
        },
        "Phone",
    )
    assert [item["condition"] for item in variants] == [None, "new"]


def test_exact_identifier_with_conflicting_seller_is_not_reassigned_by_price():
    variants = [variant(seller="Alpha"), variant("two", "Beta")]
    offer_conditions(
        variants,
        {
            "offers": {
                "@id": "one",
                "price": 100,
                "seller": {"name": "Beta"},
                "itemCondition": "NewCondition",
            }
        },
        "Phone",
    )
    assert [item["condition"] for item in variants] == [None, None]


def test_single_leaf_offer_with_unique_valid_amount_can_correspond():
    variants = [variant()]
    offer_conditions(
        variants, {"offers": {"price": "100.00", "itemCondition": "NewCondition"}}, "Phone"
    )
    assert variants[0]["condition"] == "new"


@pytest.mark.parametrize("price", [0, -1, "Infinity", "NaN", "sNaN", None, True])
def test_invalid_equal_prices_cannot_establish_offer_correspondence(price):
    variants = [variant(price=price)]
    offer_conditions(
        variants, {"offers": {"price": price, "itemCondition": "NewCondition"}}, "Phone"
    )
    assert variants[0]["condition"] is None


def test_product_and_offer_contradiction_retains_conflict_even_with_unknown_claim():
    variants = [variant(condition="used")]
    offer_conditions(
        variants,
        {
            "itemCondition": "NewCondition",
            "offers": {"@id": "one", "itemCondition": "unrecognized"},
        },
        "Phone",
    )
    assert variants[0]["condition"] is None
    assert variants[0]["_condition_evidence"]["status"] == "conflict"


def test_negated_title_condition_is_ambiguous_not_used_or_new():
    variants = [variant(condition="new")]
    offer_conditions(variants, {}, "Phone not used")
    assert variants[0]["condition"] is None
    assert variants[0]["_condition_evidence"]["status"] == "ambiguous"


def test_conflicting_conditions_in_title_do_not_select_first_claim():
    variants = [variant()]
    offer_conditions(variants, {}, "Phone used or refurbished")
    assert variants[0]["condition"] is None
    assert variants[0]["_condition_evidence"]["status"] == "conflict"


def test_product_schema_does_not_use_recommendation_with_different_sku():
    soup = BeautifulSoup(
        '<script type="application/ld+json">{"@type":"Product","sku":"other"}</script>'
        '<script type="application/ld+json">{"@type":"Product","sku":"target"}</script>',
        "html.parser",
    )
    assert product_schema(soup, "target")["sku"] == "target"
    assert product_schema(soup, "missing") == {}


def schema_soup(*nodes):
    return BeautifulSoup(
        "".join(
            '<script type="application/ld+json">' + json.dumps(node) + "</script>" for node in nodes
        ),
        "html.parser",
    )


def test_farnaa_selects_identified_detailed_product_without_merging_summary():
    url = "https://farnaa.com/product/123/mobile/phone"
    summary = {"@type": "Product", "name": "Summary", "image": "summary.jpg"}
    detailed = {"type": "Product", "id": url, "sku": "001000100010146", "name": "Detailed"}
    assert choose_farnaa_product(schema_soup(summary, detailed), url) == detailed


def test_farnaa_sku_can_select_product_among_recommendations_in_graph():
    expected = {"@type": ["Product"], "sku": "123", "name": "Observed"}
    soup = schema_soup(
        {
            "@graph": [
                {"@type": "Product", "url": "https://farnaa.com/product/456/mobile/other"},
                expected,
            ]
        }
    )
    assert choose_farnaa_product(soup, "https://farnaa.com/product/123/mobile/phone") == expected


def test_farnaa_single_product_without_identity_can_be_used_without_synthesis():
    product = {"@type": "Product", "name": "Observed"}
    assert (
        choose_farnaa_product(schema_soup(product), "https://farnaa.com/product/123/phone")
        == product
    )


@pytest.mark.parametrize(
    "nodes",
    [
        [],
        [{"@type": "Product"}, {"type": "Product"}],
        [{"@type": "Product", "url": "https://farnaa.com/product/456/other"}],
        [{"@type": "Product", "sku": "123", "url": "https://farnaa.com/product/456/other"}],
        [{"@type": "Product", "url": "https://other.example/product/123/phone"}],
        [{"@type": "Product", "sku": "123"}, {"@type": "Product", "sku": "123"}],
    ],
)
def test_farnaa_missing_conflicting_or_ambiguous_product_identity_is_rejected(nodes):
    with pytest.raises(CrawlError, match="identity"):
        choose_farnaa_product(schema_soup(*nodes), "https://farnaa.com/product/123/phone")


def test_product_schema_does_not_treat_missing_sku_as_identity_or_choose_duplicate():
    assert product_schema(schema_soup({"@type": "Product"}), "") == {}
    assert (
        product_schema(
            schema_soup(
                {"@type": "Product", "sku": "123", "name": "One"},
                {"@type": "Product", "sku": "123", "name": "Two"},
            ),
            "123",
        )
        == {}
    )
