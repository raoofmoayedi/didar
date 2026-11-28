import json
from types import SimpleNamespace

import pytest

from ingestion.http import CrawlError
from ingestion.phone_crawler import (
    PhoneJSONLDCrawler,
    phone_title_identity,
    title_offer_condition,
)


@pytest.mark.parametrize(
    ("title", "brand", "expected"),
    [
        (
            "گوشی موبایل سامسونگ مدل گلکسی A57 دو سیم کارت ظرفیت ۲۵۶ گیگابایت و رم ۸ گیگابایت",
            "samsung",
            {"model": "galaxy a57", "storage_gb": 256, "ram_gb": 8},
        ),
        (
            "گوشی موبایل شیائومی Redmi 15C 4G دو سیم کارت ظرفیت 256 گیگابایت رم 8 گیگابایت",
            "xiaomi",
            {"model": "redmi 15c 4g", "storage_gb": 256, "ram_gb": 8, "network": "4g"},
        ),
        (
            "گوشی موبایل سامسونگ مدل S25 Ultra 5G با حافظه ۲۵۶ گیگ و رم12گیگابایت -ویتنام / کارکرده",
            "samsung",
            {"model": "s25 ultra 5g", "storage_gb": 256, "ram_gb": 12, "network": "5g"},
        ),
        (
            "گوشی موبایل میدسل مدل M130 دو سیم‌کارت ظرفیت 32 مگابایت و رم 32 مگابایت",
            "میدسل",
            {"model": "m130", "storage_gb": 0.03125, "ram_gb": 0.03125},
        ),
        (
            "گوشی موبایل اپل مدل iPhone 16 Pro Max CH دو سیم کارت ظرفیت 1 ترابایت و رم 8 گیگابایت",
            "apple",
            {"model": "iphone 16 pro max ch", "storage_gb": 1024, "ram_gb": 8},
        ),
        (
            "Samsung Galaxy A17 4G mobile phone storage 128GB RAM 4GB",
            "samsung",
            {
                "model": "galaxy a17 4g mobile phone",
                "storage_gb": 128,
                "ram_gb": 4,
                "network": "4g",
            },
        ),
        (
            "گوشی موبایل سامسونگ مدل Galaxy A08 4G دو سیم کارت ظرفیت 256 گیگابایت و رم 4 گیگابایت Samsung Galaxy A08 Dual SIM 256GB Storage 4GB RAM Mobile Phone",
            "samsung",
            {"model": "galaxy a08 4g", "storage_gb": 256, "ram_gb": 4, "network": "4g"},
        ),
        (
            "mobile phone model Alpha 1TB Storage 16GB RAM",
            "",
            {"model": "alpha", "storage_gb": 1024, "ram_gb": 16},
        ),
        (
            "mobile phone model Alpha 8GB RAM 128GB ROM",
            "",
            {"model": "alpha", "storage_gb": 128, "ram_gb": 8},
        ),
    ],
)
def test_explicit_phone_title_identity(title, brand, expected):
    assert phone_title_identity(title, brand) == expected


def test_phone_title_requires_labels_and_does_not_invent_network_or_package():
    result = phone_title_identity("گوشی موبایل مدل Alpha 128GB 8GB")
    assert result == {"model": "alpha"}
    assert phone_title_identity("گوشی موبایل اقتصادی 128GB با باتری 5000") == {}
    assert phone_title_identity("قاب گوشی موبایل مدل Alpha ظرفیت 128 گیگابایت") == {}
    assert phone_title_identity("گوشی موبایل شیائومی Redmi 15C 4G", "samsung").get("model") is None


@pytest.mark.parametrize("suffix", ["رنگ مشکی", "رنگ: سفید", "color blue", "Colour: black"])
def test_explicit_color_label_does_not_split_technical_phone_model(suffix):
    assert phone_title_identity("mobile phone model Alpha " + suffix)["model"] == "alpha"


def test_color_word_in_real_model_name_is_not_a_color_label():
    assert phone_title_identity("mobile phone model Alpha Color Pro")["model"] == "alpha color pro"


def test_phone_jsonld_does_not_infer_a_color_from_title_label_alone():
    record = parse_product("گوشی موبایل مدل Alpha رنگ مشکی ظرفیت 128 گیگابایت")
    variant = record["variants"][0]
    assert variant["model"] == "alpha"
    assert not variant.get("color")
    assert not variant.get("_image_color_confirmed")


def test_phone_jsonld_keeps_selected_structured_color_independent_of_model():
    record = parse_product("گوشی موبایل مدل Alpha رنگ مشکی ظرفیت 128 گیگابایت", color="black")
    variant = record["variants"][0]
    assert variant["model"] == "alpha" and variant["color"] == "مشکی"


@pytest.mark.parametrize(
    "title",
    [
        "گوشی موبایل مدل Alpha ظرفیت 128 گیگابایت ظرفیت 256 گیگابایت",
        "گوشی موبایل مدل Alpha رم 8 گیگابایت رم 12 گیگابایت",
        "گوشی موبایل مدل Alpha 4G / 5G",
        "گوشی موبایل مدل Alpha ظرفیت 256 گیگابایت و رم 8 گیگابایت Alpha 128GB Storage 8GB RAM",
    ],
)
def test_conflicting_title_identity_fails_closed(title):
    with pytest.raises(CrawlError, match="Conflicting phone title identity"):
        phone_title_identity(title)


@pytest.mark.parametrize("alternative", ["128 گیگابایت یا 256 گیگابایت", "128 GB / 256 GB"])
def test_alternative_capacity_in_title_is_not_single_variant_evidence(alternative):
    with pytest.raises(CrawlError, match="Ambiguous phone title identity: storage"):
        phone_title_identity("گوشی موبایل مدل Alpha ظرفیت " + alternative)


def test_model_label_colon_does_not_require_intervening_space():
    assert phone_title_identity("گوشی موبایل مدل:Alpha ظرفیت 128 گیگابایت") == {
        "model": "alpha",
        "storage_gb": 128,
    }


def test_explicit_package_and_negated_network_claims():
    title = "گوشی موبایل مدل Alpha 5G ظرفیت 128 گیگابایت بسته استاندارد"
    assert phone_title_identity(title)["package"] == "standard"
    assert phone_title_identity(title)["network"] == "5g"
    assert "package" not in phone_title_identity(title + " به همراه هدیه")
    assert "network" not in phone_title_identity("گوشی موبایل مدل Alpha بدون پشتیبانی از 5G")


@pytest.mark.parametrize(
    "suffix",
    [
        "without standard package",
        "not a standard package",
        "بدون بسته استاندارد",
        "bundle",
        "به همراه هدیه",
    ],
)
def test_negated_or_unspecified_bundle_claim_never_becomes_a_package_identity(suffix):
    assert "package" not in phone_title_identity("mobile phone model Alpha " + suffix)


@pytest.mark.parametrize("network", ["4.5G", "۴.۵G", "4G / 4.5G"])
def test_lte_advanced_title_is_4g_and_not_a_false_5g_claim(network):
    assert phone_title_identity("گوشی موبایل مدل Alpha " + network)["network"] == "4g"


def test_other_decimal_text_does_not_create_a_network_claim():
    assert "network" not in phone_title_identity("گوشی موبایل مدل Alpha 3.5G")


def parse_product(title, **extra):
    product = {
        "@type": "Product",
        "name": title,
        "brand": {"name": "سامسونگ"},
        "offers": {
            "@type": "Offer",
            "price": "123000000",
            "priceCurrency": "IRR",
            "itemCondition": "https://schema.org/NewCondition",
            "availability": "https://schema.org/InStock",
        },
        **extra,
    }
    crawler = PhoneJSONLDCrawler(SimpleNamespace(config={}))
    html = '<script type="application/ld+json">' + json.dumps(product) + "</script>"
    return list(crawler.parse_html(html, "https://shop.example/product/alpha"))[0]


def test_numeric_merchant_mpn_is_replaced_with_explicit_model_not_published_without_package():
    record = parse_product(
        "گوشی موبایل سامسونگ مدل گلکسی A57 دو سیم کارت ظرفیت 256 گیگابایت و رم 8 گیگابایت",
        sku="909661",
        mpn="909661",
    )
    variant = record["variants"][0]
    assert variant["model"] == "galaxy a57"
    assert variant["brand"] == "samsung"
    assert variant["attributes"] == {"storage_gb": 256, "ram_gb": 8}
    assert record["_parser_version"] == "phone-jsonld-6"
    assert variant["price"] == "123000000" and variant["currency"] == "IRR"
    assert variant["registration"] is None


def test_explicit_numeric_model_is_preserved_and_title_model_is_not_required():
    record = parse_product("گوشی موبایل نوکیا مدل 106 دو سیم کارت", model="106", sku="106")
    assert record["variants"][0]["model"] == "106"
    record = parse_product("گوشی موبایل مدل Alpha", model="SM-A123")
    assert record["variants"][0]["model"] == "sm-a123"


def test_unknown_numeric_mpn_does_not_become_usable_model():
    record = parse_product("گوشی موبایل اقتصادی", sku="909661", mpn="909661")
    assert record["variants"][0]["model"] == ""


@pytest.mark.parametrize("mpn", ["909661", "SKU-A9981"])
def test_merchant_identifiers_remain_evidence_without_becoming_model_claims(mpn):
    record = parse_product("mobile phone economy", sku=mpn, mpn=mpn)
    variant = record["variants"][0]
    assert variant["model"] == ""
    assert variant["_model_evidence"] == {"kind": "mpn", "value": mpn}
    assert "package" not in variant["attributes"]


@pytest.mark.parametrize("mpn", ["909661", "SKU-A9981"])
@pytest.mark.parametrize("labelled_title", [True, False])
def test_nested_child_mpn_uses_only_its_own_explicit_title_model(mpn, labelled_title):
    record = parse_product(
        "mobile phone product family",
        hasVariant=[
            {
                "@type": "Product",
                "name": "mobile phone model Alpha" if labelled_title else "mobile phone economy",
                "mpn": mpn,
                "offers": {"@type": "Offer", "price": 100, "priceCurrency": "IRT"},
            }
        ],
    )
    variant = record["variants"][0]
    assert variant["model"] == ("alpha" if labelled_title else "")
    assert variant["_model_evidence"] == {"kind": "mpn", "value": mpn}
    assert variant["_phone_identity_evidence"]["schema_model"] == ""


def test_nested_explicit_numeric_model_is_not_confused_with_child_mpn():
    record = parse_product(
        "mobile phone product family",
        hasVariant=[
            {
                "@type": "Product",
                "name": "mobile phone model 106",
                "model": "106",
                "mpn": "SKU-106",
                "offers": {"@type": "Offer", "price": 100, "priceCurrency": "IRT"},
            }
        ],
    )
    variant = record["variants"][0]
    assert variant["model"] == "106"
    assert variant["_model_evidence"] == {"kind": "schema_model", "value": "106"}
    assert "identity_conflicts" not in variant["attributes"]


@pytest.mark.parametrize("model", ["Alpha 4G", "Beta 5G", "SM-A123"])
def test_unresolved_title_and_explicit_model_disagreement_requires_review(model):
    from catalog.profiles import missing_identity

    record = parse_product(
        "mobile phone model Alpha 5G storage 128GB RAM 8GB standard package",
        model=model,
    )
    variant = record["variants"][0]
    attrs = variant["attributes"]
    assert "model" in attrs["identity_conflicts"]
    assert "source_identity_conflict" in missing_identity(
        "phone", variant["brand"], variant["model"], attrs
    )
    assert variant["_phone_identity_evidence"]["schema_model"] == model
    assert attrs["source_identity"]["model_source"] == "schema_model"


@pytest.mark.parametrize(
    "title", ["mobile phone model Alpha without 5G", "گوشی موبایل مدل Alpha بدون پشتیبانی از 5G"]
)
def test_negated_title_network_cannot_be_reintroduced_by_technical_extraction(title):
    variant = parse_product(title)["variants"][0]
    assert "network" not in variant["attributes"]


def test_explicit_network_contradicting_negative_title_is_quarantined():
    variant = parse_product(
        "mobile phone model Alpha without 5G",
        additionalProperty=[{"name": "network", "value": "5g"}],
    )["variants"][0]
    assert "network" not in variant["attributes"]
    assert "network" in variant["attributes"]["identity_conflicts"]


@pytest.mark.parametrize("suffix", ["bundle", "without standard package", "بدون بسته استاندارد"])
def test_ambiguous_title_package_cannot_inherit_structured_standard_package(suffix):
    variant = parse_product(
        "mobile phone model Alpha " + suffix,
        additionalProperty=[{"name": "package", "value": "standard"}],
    )["variants"][0]
    assert "package" not in variant["attributes"]
    assert "package" in variant["attributes"]["identity_conflicts"]
    assert variant["_phone_identity_evidence"]["package"]["status"] == "ambiguous"


def test_title_and_structured_capacity_conflict_is_rejected():
    with pytest.raises(
        CrawlError, match="Conflicting phone title and structured identity: storage"
    ):
        parse_product(
            "گوشی موبایل مدل Alpha ظرفیت 256 گیگابایت",
            additionalProperty=[{"name": "storage_gb", "value": 128}],
        )


def test_equivalent_units_and_explicit_package_preserve_structured_identity_provenance():
    record = parse_product(
        "گوشی موبایل مدل Alpha 5G ظرفیت 1 ترابایت و رم 8 گیگابایت",
        additionalProperty=[
            {"name": "storage_gb", "value": "1024 GB"},
            {"name": "package", "value": "standard"},
        ],
    )
    attrs = record["variants"][0]["attributes"]
    assert attrs["storage_gb"] == 1024
    assert attrs["source_identity"]["adapter"] == "phone-jsonld"
    assert attrs["source_identity"]["version"] == 1


@pytest.mark.parametrize(
    ("suffix", "condition"),
    [
        ("کارکرده", "used"),
        ("دست دوم", "used"),
        ("refurbished", "refurbished"),
        ("جعبه باز", "open_box"),
    ],
)
def test_explicit_used_or_open_box_title_cannot_be_new_offer(suffix, condition):
    record = parse_product("گوشی موبایل مدل Alpha ظرفیت 128 گیگابایت / " + suffix)
    assert record["variants"][0]["condition"] == condition


def test_new_condition_and_unknown_registration_are_not_guessed_from_title():
    assert title_offer_condition("گوشی موبایل مدل Alpha unused") == ""
    record = parse_product("گوشی موبایل مدل Alpha ظرفیت 128 گیگابایت")
    assert record["variants"][0]["condition"] == "https://schema.org/NewCondition"
    assert record["variants"][0]["registration"] is None


def test_explicit_phone_service_terms_are_not_part_of_model():
    result = phone_title_identity(
        "گوشی موبایل مدل Alpha Not Active بدون رجیستری ظرفیت 128 گیگابایت"
    )
    assert result["model"] == "alpha"
    assert result["storage_gb"] == 128
