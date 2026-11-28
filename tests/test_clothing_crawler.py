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


def test_woocommerce_confirmed_color_images_are_selected_and_not_a_generic_hero():
    result = parse(
        crawler(),
        variable(
            row(1, "black", "l", image={"full_src": "/black.jpg"}),
            row(2, "red", "l", image={"full_src": "/red.jpg"}),
            row(3, "red", "xl", image={"full_src": "/red.jpg"}),
        ),
    )
    assert [(v["color"], v["_image_color_confirmed"]) for v in result["variants"]] == [
        ("مشکی", True),
        ("قرمز", True),
        ("قرمز", True),
    ]
    generic = parse(crawler(), variable(row(4, "black", "l", image={"full_src": "/hero.jpg"})))
    assert not generic["variants"][0].get("_image_color_confirmed")


def test_approved_merchant_option_label_uses_only_the_selected_woocommerce_value():
    markup = variable(
        row(1, "black", "l", image={"full_src": "/black.jpg"}),
        row(2, "red", "xl", image={"full_src": "/red.jpg"}),
    ).replace("attribute_pa_color", "attribute_pa_shade")
    unapproved = parse(crawler(), markup)
    assert all(not variant["color"] for variant in unapproved["variants"])
    assert all(
        any(p["label"] == "shade" for p in variant["_selected_properties"])
        for variant in unapproved["variants"]
    )
    approved = parse(
        crawler(identity_label_map={"clothing": {"shade": {"field": "colorway"}}}), markup
    )
    assert [variant["color"] for variant in approved["variants"]] == ["مشکی", "قرمز"]
    for variant in approved["variants"]:
        assert not variant["_selected_entity"]["unresolved_options"]
        assert any(
            claim["field"] == "colorway" and claim.get("approved_mapping")
            for claim in variant["_selected_identity"]
        )


def test_woocommerce_conflicting_selected_color_is_not_published_as_known():
    selected = row(1, "black", "l", image={"full_src": "/red.jpg"})
    selected["color"] = "Red"
    result = parse(crawler(), variable(selected))
    variant = result["variants"][0]
    assert variant["color"] == ""
    assert variant["_color_evidence"]["status"] == "conflict"
    assert not variant.get("_image_color_confirmed")


def test_wildcard_does_not_expand_options_or_claim_specific_size():
    result = parse(crawler(), variable(row(1, "", "")))
    assert len(result["variants"]) == 1
    variant = result["variants"][0]
    assert variant["attributes"] == {} and variant["color"] == ""
    assert variant["price"] == 680000 and variant["availability"] == "in_stock"
    assert len(variant["_selected_entity"]["unresolved_options"]) == 2


def test_parent_style_identifiers_and_selected_sku_code_have_separate_scope():
    first = row(1, "black", "l", gtin13="4006381333931")
    other = row(2, "red", "xl", sku="local-only")
    markup = (
        variable(first, other)
        .replace(
            schema(),
            schema(
                brand={"@type": "Brand", "name": "Example"},
                articleNumber="ART-42",
                gtin13="5901234123457",
                mpn="parent-local-code",
                packCount=1,
            ),
        )
        .replace('<option value="l">L</option>', '<option value="l">EU 42</option>')
    )
    record = parse(crawler(), markup)
    first, other = record["variants"]
    first_facts = {
        (fact["field"], fact.get("value", fact["raw"])) for fact in first["_selected_identity"]
    }
    other_facts = {
        (fact["field"], fact.get("value", fact["raw"])) for fact in other["_selected_identity"]
    }
    assert record["model"] == "ART-42" and first["model"] == "ART-42"
    assert first_facts >= {
        ("article_number", "ART-42"),
        ("pack_count", 1),
        ("gtin", "4006381333931"),
        ("size", "42"),
        ("size_system", "eu"),
    }
    assert first["attributes"]["size"] == "42"
    assert not any(field in {"gtin", "part_number", "size_system"} for field, _ in other_facts)
    assert not any(
        value == "parent-local-code" or value == "5901234123457"
        for _, value in first_facts | other_facts
    )


@pytest.mark.django_db
def test_primary_style_table_provides_explicit_brand_article_and_pack_size():
    selected = row(1, "black", "l")
    del selected["attributes"]["attribute_pa_color"]
    markup = (
        variable(selected)
        .replace(
            '<select name="attribute_pa_color"><option value="black">مشکی</option><option value="red">قرمز</option></select>',
            "",
        )
        .replace(
            "</form>",
            "</form><table class='woocommerce-product-attributes'>"
            "<tr><th>برند</th><td>Example</td></tr>"
            "<tr><th>کد محصول سازنده</th><td>ART-42</td></tr>"
            "<tr><th>سیستم سایزبندی</th><td>alpha</td></tr>"
            "<tr><th>تعداد در بسته</th><td>۱ عدد</td></tr>"
            "<tr><th>نوع بسته بندی</th><td>standard</td></tr>"
            "<tr><th>رنگ</th><td>مشکی</td></tr>"
            "<tr><th>سایز</th><td>L, XL</td></tr>"
            "</table><div class='related'><table class='woocommerce-product-attributes'>"
            "<tr><th>کد محصول سازنده</th><td>OTHER</td></tr>"
            "</table></div>",
        )
    )
    record = parse(crawler(), markup)
    variant = record["variants"][0]
    facts = {(fact["field"], fact["raw"]) for fact in variant["_selected_identity"]}
    assert record["brand"] == "Example" and record["model"] == "ART-42"
    assert variant["color"] == "مشکی" and variant["attributes"]["size"] == "L"
    assert facts >= {
        ("article_number", "ART-42"),
        ("size_system", "alpha"),
        ("pack_count", "۱ عدد"),
    }
    assert ("article_number", "OTHER") not in facts and ("size", "L, XL") not in facts

    from catalog.exact_identity import strict_identity
    from catalog.models import Category, Source, Store
    from ingestion.services import ingest_record
    from matching.evidence import evidence_snapshot_for_variant, selected_scope_gaps

    Category.objects.create(slug="clothing", name="Clothing")
    store = Store.objects.create(slug="clothing-example", name="Clothing Store")
    source = Source.objects.create(
        store=store, key="clothing-example", adapter="clothing", base_url="https://shop.example"
    )
    saved = ingest_record(source, record)[0]
    assert strict_identity("clothing", saved.brand, saved.model, saved.attributes).eligible
    linked = evidence_snapshot_for_variant(saved)
    assert linked["status"] == "linked"
    assert selected_scope_gaps(saved, linked["item"]) == []


def test_unresolved_options_never_inherit_default_selection_or_description():
    selected = row(1, "absent-label", "", variation_description="<p>سایز: XL</p>")
    selected.update(size="L", color="black")
    markup = variable(selected)
    variant = parse(crawler(), markup)["variants"][0]
    assert variant["color"] == "" and not variant["attributes"]
    assert len(variant["_selected_entity"]["unresolved_options"]) == 2
    assert variant["_selected_text"] == []
    assert not any(fact["field"] in {"size", "colorway"} for fact in variant["_selected_identity"])


def test_selected_variant_description_keeps_explicit_fields_without_parent_text():
    markup = variable(
        row(
            1,
            "black",
            "l",
            variation_description="<p><strong>کد مدل سازنده:</strong> ART-9</p><p>تعداد در بسته: ۲ عدد</p><script>رنگ: قرمز</script>",
        ),
        row(2, "red", "xl"),
    ).replace(schema(), schema(description="کد مدل سازنده: PARENT"))
    first, second = parse(crawler(), markup)["variants"]
    facts = {(fact["field"], fact["raw"]) for fact in first["_selected_identity"]}
    assert facts >= {("article_number", "ART-9"), ("pack_count", "۲ عدد")}
    assert first["model"] == "ART-9" and second["model"] == ""
    assert "woocommerce.variation.1.variation_description" == first["_selected_text"][0]["source"]
    assert "PARENT" not in first["_selected_text"][0]["text"]
    assert "قرمز" not in first["_selected_text"][0]["text"]
    assert second["_selected_text"] == []
    assert not any(fact["field"] == "article_number" for fact in second["_selected_identity"])


def test_simple_woo_preserves_direct_selected_schema_size_system():
    markup = (
        f'<div class="product" id="product-12"><div class="summary"><h1>{TITLE}</h1><p class="price">{price()}</p>'
        '<form class="cart"><button class="single_add_to_cart_button">افزودن</button></form></div></div>'
        + schema(size={"name": "EU 42", "sizeSystem": "EU"})
    )
    variant = parse(crawler(), markup)["variants"][0]
    assert variant["attributes"]["size"] == "42"
    assert {
        (fact["field"], fact.get("value", fact["raw"])) for fact in variant["_selected_identity"]
    } >= {("size", "42"), ("size_system", "eu")}


@pytest.mark.parametrize(
    "label,expected_system,expected_size",
    [("سایز اروپایی ۴۲٫۵", "eu", "42.5"), ("UK size 10", "uk", "10")],
)
def test_explicit_qualified_merchant_size_label_is_normalized(
    label, expected_system, expected_size
):
    markup = variable(row(1, "black", "l")).replace(
        '<option value="l">L</option>', f'<option value="l">{label}</option>'
    )
    variant = parse(crawler(), markup)["variants"][0]
    assert variant["attributes"]["size"] == expected_size
    facts = {
        (fact["field"], fact["raw"], fact.get("value")) for fact in variant["_selected_identity"]
    }
    assert ("size_system", label, expected_system) in facts
    assert ("size", label, expected_size) in facts


def test_variable_pack_count_does_not_inherit_parent_pack_composition():
    selected = row(1, "black", "l")
    selected["attributes"]["attribute_pa_pack_count"] = "two"
    markup = (
        variable(selected)
        .replace(
            "</form>",
            '<select name="attribute_pa_pack_count"><option value="two">۲ عدد</option></select></form>',
        )
        .replace(schema(), schema(packCount=1, packageSignature="single piece"))
    )
    variant = parse(crawler(), markup)["variants"][0]
    facts = {(fact["field"], fact["raw"]) for fact in variant["_selected_identity"]}
    assert ("pack_count", "۲ عدد") in facts and ("pack_count", 1) not in facts
    assert not any(field == "package_signature" for field, _ in facts)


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
