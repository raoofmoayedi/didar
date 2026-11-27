import hashlib
import json
import re

import pytest

from catalog.exact_identity import strict_identity
from catalog.profiles import (
    EXACT_CONTRACT,
    EXACT_FIELDS,
    PROFILES,
    REPLICA_PATTERN,
    authenticity_attributes,
    identity_conflicts,
    identity_key,
    missing_identity,
    normalize_attributes,
    normalize_gtin,
)


def phone(**overrides):
    return {
        "storage_gb": 256,
        "ram_gb": 8,
        "network": "5g",
        "sim_configuration": "dual_physical",
        "registration": "registered",
        "package": "standard",
        **overrides,
    }


def clothing(**overrides):
    return {
        "garment_type": "تیشرت",
        "size": "L",
        "size_system": "alpha",
        "colorway": "مشکی",
        "article_number": "ART-3928",
        "pack_count": 1,
        "package": "standard",
        **overrides,
    }


def laptop(**overrides):
    return {
        "cpu": "intel core i7-1355u",
        "gpu": "nvidia rtx 3050",
        "ram_gb": 16,
        "storage_gb": "1tb",
        "disk_type": "ssd",
        "vram_gb": 4,
        "screen_inches": 15.6,
        "resolution": "1920x1080",
        "package": "standard",
        **overrides,
    }


def old_key(category, brand, model, attrs):
    normalized = normalize_attributes(category, attrs)
    data = [
        category,
        brand,
        model,
        {
            field: normalized[field]
            for field in PROFILES[category]["identity"]
            if field in normalized
        },
    ]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def test_exact_marker_alone_keeps_legacy_hash_and_new_fields_enter_only_exact_hash():
    legacy = {"storage_gb": 256, "ram_gb": 8, "network": "5g", "package": "standard"}
    expected = old_key("phone", "samsung", "galaxy a56", legacy)
    assert identity_key("phone", "samsung", "galaxy a56", legacy) == expected
    assert (
        identity_key(
            "phone", "samsung", "galaxy a56", {**legacy, "identity_contract": EXACT_CONTRACT}
        )
        == expected
    )
    assert identity_key("phone", "samsung", "galaxy a56", phone()) == expected
    result = strict_identity("phone", "samsung", "galaxy a56", phone())
    assert result.eligible and result.key != expected
    assert result.key == identity_key("phone", "samsung", "galaxy a56", result.attributes)
    assert result.attributes["identity_contract"] == EXACT_CONTRACT


def test_exact_contract_excludes_offer_terms_and_raw_evidence_from_identity():
    attrs = phone()
    result = strict_identity("phone", "Samsung", "Galaxy A56", attrs)
    enriched = strict_identity(
        "phone",
        "Samsung",
        "Galaxy A56",
        {
            **attrs,
            "price_toman": 1,
            "color": "purple",
            "availability": "out_of_stock",
            "condition": "used",
            "warranty": "different",
            "source_identity": {"adapter": "test", "version": 3},
            "identity_evidence": {"observations": ["source text"]},
        },
    )
    assert result.key == enriched.key
    assert enriched.attributes["identity_evidence"] == {"observations": ["source text"]}
    assert enriched.attributes["source_identity"] == {"adapter": "test", "version": 3}


def test_historical_free_form_extra_metadata_does_not_change_or_invalidate_legacy_keys():
    base = {
        "cpu": "intel core i7",
        "gpu": "nvidia rtx 3050",
        "ram_gb": 8,
        "storage_gb": 512,
        "package": "standard",
    }
    legacy = {**base, "ssd_gb": "not supplied", "part_number": ["catalogue-a", "catalogue-b"]}
    assert identity_key("laptop", "lenovo", "ideapad", legacy) == identity_key(
        "laptop", "lenovo", "ideapad", base
    )
    strict = strict_identity("laptop", "lenovo", "ideapad", legacy)
    assert not strict.eligible and strict.errors


@pytest.mark.parametrize(
    "field,value",
    [
        ("registration", "unregistered"),
        ("activation", "active"),
        ("part_number", "A3434"),
        ("region", "za/a"),
        ("sim_configuration", "physical_esim"),
    ],
)
def test_known_phone_discriminators_are_hard_conflicts_and_change_exact_key(field, value):
    base = phone(activation="not_active", part_number="A3433", region="ch/a")
    changed = {**base, field: value}
    assert field in identity_conflicts("phone", base, changed)
    if field not in PROFILES["phone"]["identity"]:
        assert identity_key("phone", "apple", "iphone 17", base) == identity_key(
            "phone", "apple", "iphone 17", changed
        )
    left = strict_identity("phone", "apple", "iphone 17", base)
    right = strict_identity("phone", "apple", "iphone 17", changed)
    assert left.eligible and right.eligible
    assert left.key != right.key


def test_missing_critical_phone_fields_remain_missing_and_legacy_api_is_preserved():
    attrs = {"storage_gb": 256, "package": "standard"}
    assert missing_identity("phone", "samsung", "galaxy a56", attrs) == []
    result = strict_identity("phone", "samsung", "galaxy a56", attrs)
    assert result.key is None
    assert set(result.missing) >= {"ram_gb", "network", "registration", "sim_configuration"}
    apple = strict_identity("phone", "apple", "iphone 17", phone())
    assert set(apple.missing) >= {"activation", "part_number", "region"}
    unknown_sim = strict_identity(
        "phone",
        "apple",
        "iphone 17",
        phone(
            activation="active", region="za/a", part_number="A1841", sim_configuration="dual_sim"
        ),
    )
    assert "ambiguous_apple_sim_configuration" in unknown_sim.errors
    assert not unknown_sim.eligible


def test_gtin_requires_valid_check_digit_and_normalizes_equivalent_encodings():
    assert normalize_gtin("4006381333931") == "04006381333931"
    assert normalize_gtin("04006381333931") == "04006381333931"
    assert normalize_gtin("4006381333932") == ""
    assert normalize_gtin("00000000") == ""
    attrs = clothing(article_number=None, gtin="4006381333931")
    assert strict_identity("clothing", "shirtco", "A21", attrs).eligible
    invalid = strict_identity("clothing", "shirtco", "A21", {**attrs, "gtin": "4006381333932"})
    assert not invalid.eligible and "invalid_gtin" in invalid.errors
    assert not identity_conflicts("clothing", attrs, {**attrs, "gtin": "04006381333931"})


def test_clothing_requires_verified_article_identifier_size_system_and_selected_colorway():
    attrs = clothing(article_number=None)
    result = strict_identity("clothing", "shirtco", "تیشرت ساده", attrs)
    assert "article_identifier" in result.missing
    assert result.key is None
    exact = strict_identity("clothing", "shirtco", "art-3928", clothing())
    assert exact.eligible
    for field in ("size_system", "colorway", "pack_count"):
        result = strict_identity("clothing", "shirtco", "art-3928", clothing(**{field: None}))
        assert field in result.missing and not result.eligible


def test_clothing_size_system_colorway_and_pack_count_differentiate_exact_identity():
    base = clothing(size="40", size_system="eu")
    exact = strict_identity("clothing", "shirtco", "art-3928", base)
    for field, alternative in (("size_system", "uk"), ("colorway", "قرمز"), ("pack_count", 2)):
        changed = {**base, field: alternative}
        assert field in identity_conflicts("clothing", base, changed)
        changed_result = strict_identity("clothing", "shirtco", "art-3928", changed)
        assert changed_result.eligible
        assert exact.key != changed_result.key


@pytest.mark.parametrize("size", ["M/L", "36-40", "2-4 سال", "M تا XL", "*", "all sizes"])
def test_range_and_wildcards_do_not_qualify_as_exact_selected_size(size):
    result = strict_identity("clothing", "shirtco", "art-3928", clothing(size=size))
    assert not result.eligible
    assert "ambiguous_size" in result.errors


def test_free_size_requires_explicit_range_or_named_measurements():
    attrs = clothing(size="فری سایز", size_system="free_size")
    missing = strict_identity("clothing", "shirtco", "art-3928", attrs)
    assert not missing.eligible and "free_size_evidence" in missing.missing
    observed_range = strict_identity(
        "clothing", "shirtco", "art-3928", {**attrs, "size_range": "36 تا 42"}
    )
    assert observed_range.eligible
    measurements = {"chest_cm": "104", "length": "68 cm"}
    measured = strict_identity(
        "clothing", "shirtco", "art-3928", {**attrs, "measurements": measurements}
    )
    reordered = strict_identity(
        "clothing",
        "shirtco",
        "art-3928",
        {**attrs, "measurements": dict(reversed(list(measurements.items())))},
    )
    assert measured.eligible and measured.key == reordered.key
    ambiguous = strict_identity(
        "clothing", "shirtco", "art-3928", {**attrs, "measurements": {"chest": "104"}}
    )
    assert not ambiguous.eligible and "invalid_measurements" in ambiguous.errors
    reversed_range = strict_identity(
        "clothing", "shirtco", "art-3928", {**attrs, "size_range": "42-36"}
    )
    assert not reversed_range.eligible and "invalid_size_range" in reversed_range.errors


def test_laptop_storage_type_components_and_graphics_memory_are_distinguished():
    attrs = laptop()
    result = strict_identity("laptop", "lenovo", "ideapad 5", attrs)
    assert result.eligible
    mixed = laptop(disk_type="ssd+hdd", ssd_gb=512, hdd_gb=512)
    assert "disk_type" in identity_conflicts("laptop", attrs, mixed)
    mixed_result = strict_identity("laptop", "lenovo", "ideapad 5", mixed)
    assert mixed_result.eligible and mixed_result.key != result.key
    contradictory = strict_identity("laptop", "lenovo", "ideapad 5", {**mixed, "hdd_gb": 256})
    assert "conflicting_storage_components" in contradictory.errors
    assert not contradictory.eligible
    missing_components = strict_identity(
        "laptop", "lenovo", "ideapad 5", laptop(disk_type="ssd+hdd", ssd_gb=512)
    )
    assert "hdd_gb" in missing_components.missing
    assert "vram_gb" in identity_conflicts("laptop", attrs, laptop(vram_gb=8))
    shared = strict_identity(
        "laptop", "lenovo", "ideapad 5", laptop(vram_gb=0, gpu_memory_type="shared")
    )
    assert shared.eligible


def test_bundle_identity_needs_contents_and_tv_resolution_is_a_conflict():
    bundle = strict_identity(
        "console", "sony", "ps5", {"storage_gb": 825, "edition": "digital", "package": "bundle"}
    )
    assert not bundle.eligible and "package_signature" in bundle.missing
    assert "resolution" in identity_conflicts(
        "television", {"resolution": "1920x1080"}, {"resolution": "3840x2160"}
    )
    assert "resolution" in EXACT_FIELDS["television"]


@pytest.mark.parametrize(
    "title", ["پلی استیشن 4 کپی خور", "PS4 کپی‌خور", "PS4 کپیخور", "PS4 کپی-خور"]
)
def test_copy_playable_console_is_not_replica(title):
    assert authenticity_attributes({}, title) == {}
    assert not re.search(REPLICA_PATTERN, title, re.I)
    assert authenticity_attributes({}, title + " - های کپی") == {"authenticity": "replica"}
