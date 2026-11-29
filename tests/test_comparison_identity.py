"""The new canonical projection cannot fabricate missing identity evidence."""

import pytest

from catalog.comparison_identity import (
    COMPARISON_CONTRACT,
    NON_IPHONE_PHONE_COMPARISON_CONTRACT,
    PACKAGE_REQUIRED_COMPARISON_CONTRACT,
    comparison_identity,
    normalize_package_signature,
)
from catalog.exact_identity import strict_identity


def phone(**changes):
    return {
        "storage_gb": 256,
        "ram_gb": 8,
        "network": "5g",
        "sim_configuration": "dual_physical",
        "registration": "registered",
        **changes,
    }


def test_package_signatures_preserve_quantity_punctuation_and_unknowns():
    assert normalize_package_signature(
        "USB-C cable، adapter (20W / 5V)"
    ) == normalize_package_signature("adapter (20W / 5V), USB-C cable")
    assert normalize_package_signature("1,000 mAh, cable") != normalize_package_signature(
        "1, 000 mAh, cable"
    )
    assert normalize_package_signature("cable, cable") != normalize_package_signature("cable")
    assert normalize_package_signature("adapter A/B") != normalize_package_signature(
        "adapter A / B"
    )
    for ambiguous in (
        "",
        "طبق تصویر",
        "cable or adapter",
        "کابل یا آداپتور",
        "adapter (20W",
        "standard",
        "بسته استاندارد",
        "full set",
        "کابل، مطابق تصویر محصول",
    ):
        assert normalize_package_signature(ambiguous) == ""


def test_ordinary_box_does_not_affect_new_comparison_identity():
    missing = comparison_identity("phone", "example", "x", phone())
    standard = comparison_identity("phone", "example", "x", phone(package="standard"))
    assert missing.eligible and "package" not in missing.missing
    assert missing.key == standard.key and missing.package_basis == "ordinary"
    assert "package" not in missing.attributes and "package" not in standard.attributes
    legacy = comparison_identity(
        "phone", "example", "x", phone(), contract=PACKAGE_REQUIRED_COMPARISON_CONTRACT
    )
    assert not legacy.eligible and "package" in legacy.missing
    proven = comparison_identity("phone", "example", "x", phone(gtin="4006381333931"))
    assert proven.eligible and proven.package_basis == "gtin"
    assert "package" not in proven.attributes
    invalid = comparison_identity("phone", "example", "x", phone(gtin="4006381333932"))
    assert not invalid.eligible
    assert not strict_identity("phone", "example", "x", phone(gtin="4006381333931")).eligible
    ambiguous = comparison_identity("phone", "example", "x", phone(package="probably standard"))
    assert not ambiguous.eligible


def test_camera_contents_without_exact_lens_or_selected_unit_identifier_are_incomplete():
    unknown = comparison_identity("camera", "example", "x", {})
    assert not unknown.eligible and "lens" in unknown.missing
    bare_list = {"package_signature": "camera body, lens"}
    incomplete = comparison_identity("camera", "example", "x", bare_list)
    assert not incomplete.eligible and "lens" in incomplete.missing
    with_lens = comparison_identity("camera", "example", "x", {**bare_list, "lens": "18-55 mm"})
    assert with_lens.eligible and with_lens.package_basis == "contents"
    selected_unit = comparison_identity(
        "camera", "example", "x", {**bare_list, "gtin": "4006381333931"}
    )
    assert selected_unit.eligible and selected_unit.package_basis == "gtin"
    body = comparison_identity("camera", "example", "x", {"package": "body"})
    assert body.eligible


@pytest.mark.parametrize(
    "changed",
    [
        {"storage_gb": 128},
        {"ram_gb": 6},
        {"network": "4g"},
        {"sim_configuration": "physical_esim"},
        {"package_signature": "cable, adapter"},
    ],
)
def test_phone_orderable_discriminators_change_key(changed):
    base = phone(package_signature="cable")
    first = comparison_identity("phone", "example", "x", base)
    second = comparison_identity("phone", "example", "x", {**base, **changed})
    assert first.eligible and second.eligible and first.key != second.key


def test_non_iphone_registration_is_optional_and_previous_keys_keep_their_policy():
    attrs = phone()
    attrs.pop("registration")
    unknown = comparison_identity("phone", "samsung", "galaxy a56", attrs)
    registered = comparison_identity(
        "phone", "samsung", "galaxy a56", {**attrs, "registration": "registered"}
    )
    unregistered = comparison_identity(
        "phone", "samsung", "galaxy a56", {**attrs, "registration": "unregistered"}
    )
    disputed = comparison_identity(
        "phone", "samsung", "galaxy a56", {**attrs, "identity_conflicts": ["registration"]}
    )
    assert unknown.eligible and unknown.contract == NON_IPHONE_PHONE_COMPARISON_CONTRACT
    assert unknown.key == registered.key == unregistered.key == disputed.key
    assert "registration" not in registered.attributes
    assert not comparison_identity(
        "phone",
        "samsung",
        "galaxy a56",
        {**attrs, "identity_conflicts": ["registration", "storage_gb"]},
    ).eligible
    old = comparison_identity("phone", "samsung", "galaxy a56", attrs, contract=COMPARISON_CONTRACT)
    assert not old.eligible and "registration" in old.missing


def test_iphone_registration_remains_required_and_distinguishes_keys():
    attrs = phone(
        activation="not_active", part_number="za/a", region="za", sim_configuration="dual_physical"
    )
    first = comparison_identity("phone", "apple", "iphone 17 pro", attrs)
    second = comparison_identity(
        "phone", "apple", "iphone 17 pro", {**attrs, "registration": "unregistered"}
    )
    assert first.eligible and second.eligible and first.key != second.key
    attrs.pop("registration")
    missing = comparison_identity("phone", "apple", "iphone 17 pro", attrs)
    assert not missing.eligible and "registration" in missing.missing


def test_esim_count_is_not_guessed_and_bundle_composition_is_required():
    first = comparison_identity(
        "phone", "example", "x", phone(package="standard", sim_configuration="esim_only")
    )
    second = comparison_identity(
        "phone",
        "example",
        "x",
        phone(package="standard", sim_configuration="esim_only", sim_count=2),
    )
    assert first.key != second.key
    bundle = comparison_identity("phone", "example", "x", phone(package="bundle"))
    assert not bundle.eligible and "package_signature" in bundle.missing
    assert not comparison_identity("phone", "example", "x", phone(package="full set")).eligible


def test_laptop_redundant_capacity_is_supplementary_but_disk_and_vram_remain_identity():
    attrs = {
        "cpu": "intel core i7-1355u",
        "gpu": "nvidia rtx 3050",
        "ram_gb": 16,
        "storage_gb": 1024,
        "disk_type": "ssd",
        "vram_gb": 4,
        "screen_inches": 15.6,
        "resolution": "1920x1080",
        "package": "standard",
    }
    original = comparison_identity("laptop", "example", "x", attrs)
    redundant = comparison_identity("laptop", "example", "x", {**attrs, "ssd_gb": 1024})
    assert original.eligible and redundant.key == original.key
    assert redundant.supplementary["ssd_gb"] == 1024
    assert not comparison_identity("laptop", "example", "x", {**attrs, "ssd_gb": 512}).eligible
    vram = comparison_identity("laptop", "example", "x", {**attrs, "vram_gb": 6})
    assert vram.eligible and vram.key != original.key


def test_tv_refresh_is_an_identity_discriminator_not_a_display_only_spec():
    attrs = {
        "screen_inches": 55,
        "panel": "oled",
        "resolution": "3840x2160",
        "package": "standard",
        "refresh_hz": 60,
    }
    first = comparison_identity("television", "example", "x", attrs)
    other = comparison_identity("television", "example", "x", {**attrs, "refresh_hz": 120})
    assert first.eligible and other.eligible and first.key != other.key
