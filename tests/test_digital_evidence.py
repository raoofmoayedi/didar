import pytest

from ingestion.digital_evidence import (
    digital_property_claims,
    digital_text_claims,
    reconcile_digital_claims,
)
from ingestion.identity_evidence import property_claims
from ingestion.retailers import technical_attributes


def values(claims):
    return {(claim["field"], claim["value"]) for claim in claims}


def test_sim_count_and_precise_format_reconcile_but_conflicts_survive():
    rows = {"تعداد سیم کارت": "دو عدد", "توضیحات سیم کارت": "دو سیم کارت (نانو سیم - همزمان فعال)"}
    claims = digital_property_claims("phone", rows, "spec")
    assert values(claims) == {("sim_count", 2), ("sim_configuration", "dual_physical")}
    assert {claim["raw"] for claim in claims} == set(rows.values())
    single = digital_text_claims("phone", "گوشی تک سیم کارت", "title")
    both = reconcile_digital_claims([*claims, *single])
    assert ("sim_configuration", "single_sim") in values(both)
    assert ("sim_configuration", "dual_physical") in values(both)


def test_multi_market_sim_description_is_not_selected_sku_evidence():
    alternative = "تک سیم کارت (نانو سیم و eSIM)، دو سیم کارت dual stand-by (2 نانو سیم + eSIM)"
    assert digital_property_claims("phone", {"تعداد سیم کارت": alternative}, "spec") == []


def test_laptop_disk_components_and_dedicated_memory_are_typed():
    rows = {
        "نوع حافظه داخلی": "HDD + SSD",
        "مشخصات حافظه داخلی": "۱ ترابایت HDD و 128 گیگابایت SSD",
        "حافظه اختصاصی گرافیک": "دو گیگابایت GDDR5",
    }
    claims = digital_property_claims("laptop", rows, "spec")
    assert values(claims) == {
        ("disk_type", "ssd+hdd"),
        ("ssd_gb", 128),
        ("hdd_gb", 1024),
        ("vram_gb", 2),
        ("gpu_memory_type", "dedicated"),
    }
    assert values(
        digital_property_claims(
            "laptop", {"حافظه اختصاصی گرافیک": "بدون حافظه گرافیکی مجزا"}, "spec"
        )
    ) == {("gpu_memory_type", "shared"), ("vram_gb", 0)}
    assert not digital_property_claims(
        "laptop", {"نوع حافظه داخلی": "5400RPM", "حافظه اختصاصی گرافیک": "4"}, "spec"
    )


@pytest.mark.parametrize(
    "category,label,raw,expected",
    [
        ("audio", "نویز کنسلینگ فعال یا ANC", "ندارد", ("anc", False)),
        ("audio", "anc", False, ("anc", False)),
        ("watch", "جنس بدنه", "بدنه از جنس فولاد ضدزنگ", ("case_material", "stainless steel")),
        ("console", "ظرفیت هارد دیسک", "۱ ترابایت از نوع SSD", ("storage_gb", 1024)),
        ("console", "ریجن دستگاه", "اروپا CFI-2116", ("region", "europe")),
        ("phone", "وضعیت اکتیو", "Not Active", ("activation", "not_active")),
        ("phone", "رجیستری", "بدون رجیستری", ("registration", "unregistered")),
    ],
)
def test_explicit_typed_identity_is_reusable(category, label, raw, expected):
    claims = digital_property_claims(category, {label: raw}, "spec")
    assert expected in values(claims)
    assert claims[0]["raw"] == raw


def test_unlabelled_model_and_non_active_noise_cancellation_supply_no_facts():
    assert (
        digital_property_claims("phone", {"پارت نامبر": "LL/A", "کشور سازنده": "چین"}, "spec") == []
    )
    assert digital_property_claims("audio", {"قابلیت نویز کنسلینگ": "دارد"}, "spec") == []
    assert digital_property_claims("console", {"ظرفیت هارد دیسک": "825 SSD"}, "spec") == []


def test_phone_title_registration_activation_and_region_preserve_full_quote():
    title = "گوشی مدل نمونه Not Active بدون رجیستری ریجن اروپا"
    claims = digital_text_claims("phone", title, "title")
    assert values(claims) == {
        ("registration", "unregistered"),
        ("activation", "not_active"),
        ("region", "europe"),
    }
    assert all(claim["raw"] == title for claim in claims)


@pytest.mark.parametrize(
    "title",
    [
        "گوشی با و بدون رجیستری",
        "گوشی با/بدون رجیستری",
        "گوشی رجیستر شده یا نشده",
        "گوشی تک یا دو سیم کارت",
        "mobile phone single/dual sim",
        "گوشی ریجن اروپا یا آمریکا",
        "گوشی اکتیو یا نات اکتیو",
    ],
)
def test_title_with_unresolved_option_range_cannot_prove_selected_attribute(title):
    assert digital_text_claims("phone", title, "title") == []


def test_explicit_unit_in_typed_property_label_is_preserved():
    assert values(
        digital_property_claims("laptop", {"حافظه اختصاصی گرافیک (گیگابایت)": "۴"}, "spec")
    ) == {("vram_gb", 4), ("gpu_memory_type", "dedicated")}


@pytest.mark.parametrize(
    "text,generation", [("5G، 4G، 3G، 2G", "5g"), ("GSM / HSPA / LTE", "4g"), ("4.5G", "4g")]
)
def test_network_property_normalizes_selected_supported_generations(text, generation):
    assert values(digital_property_claims("phone", {"شبکه های ارتباطی": text}, "spec")) == {
        ("network", generation)
    }


def test_network_does_not_infer_from_radio_frequencies_or_options():
    for text in ("5GHz", "Bluetooth, Wi-Fi", "4G یا 5G"):
        assert digital_property_claims("phone", {"شبکه های ارتباطی": text}, "spec") == []
    assert not digital_text_claims("phone", "گوشی مدل X بدون پشتیبانی از 5G", "title")
    assert ("network", "5g") in values(
        digital_text_claims("phone", "گوشی 5G بدون رجیستری", "title")
    )


def test_audio_connection_typing_reconciles_wireless_and_bluetooth_without_guessing():
    assert values(digital_property_claims("audio", {"نوع اتصال": "بی سیم"}, "spec")) == {
        ("connection", "wireless")
    }
    assert values(
        digital_property_claims("audio", {"نوع اتصال": "بی سیم", "نسخه بلوتوث": "5.3"}, "spec")
    ) == {("connection", "bluetooth")}
    assert values(
        digital_property_claims(
            "audio", {"نوع اتصال": "با سیم و بی سیم", "نسخه بلوتوث": "5.3"}, "spec"
        )
    ) == {("connection", "wired+bluetooth")}
    conflicting = digital_property_claims(
        "audio", {"نوع اتصال": "با سیم", "بلوتوث": "دارد"}, "spec"
    )
    assert values(conflicting) == {("connection", "wired"), ("connection", "bluetooth")}


def test_tablet_connectivity_uses_explicit_sim_status_and_mobile_standards():
    assert values(digital_property_claims("tablet", {"شبکه های ارتباطی": "GSM / LTE"}, "spec")) == {
        ("connectivity", "cellular"),
        ("network", "4g"),
    }
    assert values(
        digital_property_claims("tablet", {"قابلیت پشتیبانی از سیم کارت": "ندارد"}, "spec")
    ) == {("connectivity", "wifi")}
    assert digital_property_claims("watch", {"قابلیت پشتیبانی از سیم کارت": "ندارد"}, "spec") == []


@pytest.mark.parametrize(
    "raw,configuration,count",
    [
        ("دارد - یک سیم کارت", "single_sim", 1),
        ("تک سیم کارت (نانو سیم)", "single_physical", 1),
        ("دارد - دو سیم کارت", "dual_sim", 2),
    ],
)
def test_tablet_sim_support_row_preserves_explicit_selected_sim_details(raw, configuration, count):
    claims = digital_property_claims("tablet", {"قابلیت پشتیبانی از سیم کارت": raw}, "spec")
    assert values(claims) == {
        ("connectivity", "cellular"),
        ("sim_configuration", configuration),
        ("sim_count", count),
    }
    assert all(claim["raw"] == raw for claim in claims)


@pytest.mark.parametrize("raw", ["دارد", "دارد با قابلیت مکالمه", "دارد - یک یا دو سیم کارت"])
def test_tablet_sim_support_without_exact_count_only_proves_connectivity(raw):
    assert values(
        digital_property_claims("tablet", {"قابلیت پشتیبانی از سیم کارت": raw}, "spec")
    ) == {("connectivity", "cellular")}


@pytest.mark.parametrize("panel", ["IPS", "PVA", "QLED"])
def test_explicit_display_technology_label_provides_panel_evidence(panel):
    rows = {"تکنولوژی صفحه نمایش": panel}
    claims = property_claims(rows, "spec", category="television")
    assert len(claims) == 1 and claims[0]["field"] == "panel" and claims[0]["raw"] == panel
    evidence = {}
    attrs = technical_attributes("television", rows, "Test TV", "Test TV", evidence=evidence)
    assert attrs["panel"] == panel.lower()
    assert evidence["panel"]["status"] == "observed"
    assert evidence["panel"]["observations"][0]["raw"] == panel


def test_connection_title_options_do_not_establish_selected_sku():
    assert digital_text_claims("audio", "headphones wired or wireless", "title") == []
    assert digital_text_claims("tablet", "Tablet Wi-Fi / Cellular", "title") == []
    assert digital_text_claims("phone", "mobile phone Model X not 5G", "title") == []
