"""Synthetic fixtures for observed public clothing offer shapes."""

import html
import json
from types import SimpleNamespace

import pytest

from ingestion.clothing_crawler import ClothingCrawler

URL = "https://shop.example/product/shirt/"
TITLE = "پیراهن مردانه"


def crawler(**config):
    return ClothingCrawler(
        SimpleNamespace(adapter="clothing", base_url="https://shop.example", config=config)
    )


def schema(**overrides):
    product = {
        "@type": "Product",
        "name": TITLE,
        "url": URL,
        "sku": "local-sku",
        "image": "https://shop.example/hero.jpg",
        "offers": {
            "@type": "Offer",
            "price": 680000,
            "priceCurrency": "IRR",
            "availability": "https://schema.org/InStock",
        },
        **overrides,
    }
    return '<script type="application/ld+json">' + json.dumps(product) + "</script>"


def price(amount=680000):
    return f'<span class="woocommerce-Price-amount"><bdi>{amount:,} <span class="woocommerce-Price-currencySymbol">تومان</span></bdi></span>'


def variable(*rows):
    state = html.escape(json.dumps(list(rows)), quote=True)
    return (
        '<div id="product-12" class="product"><div class="summary"><div class="summary-inner">'
        f'<h1 class="product_title">{TITLE}</h1><p class="price">{price()}</p>'
        f'<form class="variations_form cart" data-product_id="12" data-product_variations="{state}">'
        '<select name="attribute_pa_color"><option value="black">مشکی</option><option value="red">قرمز</option></select>'
        '<select name="attribute_%d8%b3%d8%a7%db%8c%d8%b2"><option value="l">L</option><option value="xl">XL</option></select>'
        '</form></div></div><div class="woocommerce-product-gallery"><img class="wp-post-image" src="/hero.jpg"></div></div>'
        + schema()
    )


def row(identifier, color, size, *, stock=True, **changes):
    return {
        "variation_id": identifier,
        "attributes": {"attribute_pa_color": color, "attribute_%d8%b3%d8%a7%db%8c%d8%b2": size},
        "display_price": 680000,
        "is_in_stock": stock,
        "is_purchasable": True,
        "variation_is_active": True,
        "variation_is_visible": True,
        "backorders_allowed": False,
        "price_html": "",
        "image": {"full_src": "/color.jpg"},
        **changes,
    }


def parse(source, markup):
    return next(
        source.parse_html(
            markup,
            URL,
            {"category": "clothing", "attributes": {"garment_type": "پیراهن", "gender": "مردانه"}},
        )
    )


def test_woocommerce_uses_observed_toman_and_actual_combination_stock():
    result = parse(crawler(), variable(row(1, "black", "l"), row(2, "red", "xl", stock=False)))
    assert result["external_id"] == "12"
    assert result["_variants_complete"] is True
    a, b = result["variants"]
    assert a["attributes"] == {"size": "L"}
    assert a["color"] == "مشکی"
    assert a["price"] == 680000 and a["currency"] == "IRT"
    assert a["availability"] == "in_stock"
    assert b["attributes"] == {"size": "XL"} and b["color"] == "قرمز"
    assert b["price"] is None and b["availability"] == "out_of_stock"
    assert not a.get("_image_color_confirmed")
    assert not b.get("_image_color_confirmed")


def test_wildcard_does_not_expand_options_or_claim_specific_size():
    result = parse(crawler(), variable(row(1, "", "")))
    assert len(result["variants"]) == 1
    variant = result["variants"][0]
    assert variant["attributes"] == {} and variant["color"] == ""
    assert variant["price"] == 680000 and variant["availability"] == "in_stock"


def test_selected_clothing_options_preserve_color_and_only_explicit_size_system():
    first = row(1, "black", "l")
    first["attributes"]["attribute_pa_size_system"] = "eu"
    second = row(2, "red", "xl")
    markup = variable(first, second).replace(
        "</form>",
        '<select name="attribute_pa_size_system"><option value="eu">EU</option></select></form>',
    )
    a, b = parse(crawler(), markup)["variants"]
    assert {(fact["field"], fact["raw"]) for fact in a["_selected_identity"]} >= {
        ("size", "L"),
        ("size_system", "EU"),
        ("colorway", "مشکی"),
    }
    assert {(fact["field"], fact["raw"]) for fact in b["_selected_identity"]} >= {
        ("size", "XL"),
        ("colorway", "قرمز"),
    }
    assert not any(fact["field"] == "size_system" for fact in b["_selected_identity"])


def test_conflicting_variant_ui_price_is_not_used():
    result = parse(crawler(), variable(row(1, "black", "l", price_html=price(700000))))
    assert result["variants"][0]["price"] is None


def test_placeholder_image_is_rejected_and_page_photo_is_preserved():
    result = parse(
        crawler(),
        variable(row(1, "black", "l", image={"full_src": "/woocommerce-placeholder.png"})),
    )
    assert result["image_url"] == "https://shop.example/hero.jpg"
    assert result["variants"][0]["image_url"] == ""


def test_elementor_primary_price_excludes_related_products():
    markup = variable(row(1, "black", "l")).replace(
        f'<p class="price">{price()}</p>',
        '<div class="wd-single-price elementor-widget-wd_single_product_price">'
        f'<div class="elementor-widget-container"><p class="price">{price()}</p></div></div>'
        f'<div class="related"><p class="price">{price(900000)}</p></div>',
    )
    assert parse(crawler(), markup)["variants"][0]["price"] == 680000


@pytest.mark.parametrize("disabled", [True, False])
def test_elementor_simple_offer_checks_inactive_purchase_section(disabled):
    section_class = "wd-section-disabled" if disabled else ""
    markup = (
        f'<div class="product" id="product-12"><h1>{TITLE}</h1>'
        '<div class="wd-single-price elementor-widget-wd_single_product_price">'
        f'<div class="elementor-widget-container"><p class="price">{price()}</p></div></div>'
        f'<section class="{section_class}"><div class="wd-single-add-cart">'
        '<form class="cart"><button class="single_add_to_cart_button">Buy</button></form>'
        "</div></section></div>" + schema()
    )
    variant = parse(crawler(), markup)["variants"][0]
    assert variant["price"] == (None if disabled else 680000)
    assert variant["availability"] == ("unknown" if disabled else "in_stock")


@pytest.mark.parametrize("available", [True, False])
def test_simple_woo_price_uses_primary_ui_and_requires_purchase_control(available):
    button = (
        '<form class="cart"><button class="single_add_to_cart_button">افزودن به سبد</button></form>'
        if available
        else ""
    )
    markup = (
        f'<div class="product" id="product-12"><div class="summary"><h1>{TITLE}</h1><p class="price">{price()}</p>{button}</div></div>'
        + schema()
    )
    record = parse(crawler(), markup)
    variant = record["variants"][0]
    assert record["external_id"] == "12"
    assert variant["price"] == (680000 if available else None)
    assert variant["availability"] == ("in_stock" if available else "unknown")


def test_page_quote_does_not_claim_selectable_color_or_size():
    markup = schema(
        size="XL",
        color="مشکی",
        offers={
            "@type": "Offer",
            "price": 6800000,
            "priceCurrency": "IRR",
            "availability": "InStock",
        },
    )
    record = parse(crawler(page_level_offers=True), markup)
    variant = record["variants"][0]
    assert "size" not in record["attributes"] and "size" not in variant["attributes"]
    assert variant["color"] == "" and variant["availability"] == "unknown"
    assert variant["price"] == 6800000


def test_clothing_titles_do_not_confuse_a_material_word_with_a_set():
    from ingestion.clothing_crawler import _title_attributes

    assert _title_attributes("شومیز زنانه طرح پوست مار", {})["garment_type"] == "بلوز"
    assert _title_attributes("تیشرت و شلوار مردانه", {})["garment_type"] == "ست"
