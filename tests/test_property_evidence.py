"""Specification evidence fixtures are synthetic; they make no live retailer claims."""

from copy import deepcopy

import pytest

from ingestion.property_evidence import extract_property_attributes

LABELS = {
    "storage_gb": ["حافظه داخلی", "ظرفیت حافظه"],
    "ram_gb": ["حافظه RAM", "ظرفیت رم"],
}


def test_equivalent_units_and_aliases_keep_all_observations():
    properties = [
        {"label": "حافظه داخلی", "value": "۱ TB", "source": "spec-table:1"},
        {"label": "ظرفیت حافظه", "value": "1024 GB", "source": "api:capacity"},
        {"label": "حافظه داخلی", "value": "1048576 مگابایت", "source": "spec-table:2"},
    ]
    attributes, evidence = extract_property_attributes("phone", properties, LABELS)

    assert attributes == {"storage_gb": 1024}
    assert evidence["storage_gb"] == {
        "status": "observed",
        "value": 1024,
        "observations": [
            {
                "source": item["source"],
                "label": item["label"],
                "raw": item["value"],
                "normalized": 1024,
            }
            for item in properties
        ],
    }
    assert evidence["ram_gb"] == {"status": "missing", "observations": []}


def test_duplicate_label_conflict_is_not_overwritten():
    attributes, evidence = extract_property_attributes(
        "phone",
        [
            {"label": "حافظه داخلی", "value": "128 GB", "source": "spec:1"},
            {"label": "حافظه داخلی", "value": "256 GB", "source": "spec:2"},
        ],
        LABELS,
    )

    assert attributes == {"identity_conflicts": ["storage_gb"]}
    assert evidence["storage_gb"]["status"] == "conflict"
    assert "value" not in evidence["storage_gb"]
    assert [item["normalized"] for item in evidence["storage_gb"]["observations"]] == [128, 256]


def test_distinct_aliases_with_different_values_conflict():
    attributes, evidence = extract_property_attributes(
        "phone", {"حافظه RAM": "۸ گیگابایت", "ظرفیت رم": "12 GB"}, LABELS
    )

    assert attributes == {"identity_conflicts": ["ram_gb"]}
    assert evidence["ram_gb"]["status"] == "conflict"


@pytest.mark.parametrize("value", [None, "", "نامشخص", "UNKNOWN", "N/A", "-", "—"])
def test_unknown_is_missing_without_inventing_a_value(value):
    attributes, evidence = extract_property_attributes("phone", {"ram_gb": value}, LABELS)

    assert attributes == {}
    assert evidence["ram_gb"] == {
        "status": "missing",
        "observations": [{"source": "properties", "label": "ram_gb", "raw": value}],
    }


def test_unknown_claim_does_not_contradict_an_observed_claim():
    attributes, evidence = extract_property_attributes(
        "phone", {"حافظه RAM": "نامشخص", "ظرفیت رم": "8 GB"}, LABELS
    )

    assert attributes == {"ram_gb": 8}
    assert evidence["ram_gb"]["status"] == "observed"
    assert "normalized" not in evidence["ram_gb"]["observations"][0]


@pytest.mark.parametrize(
    "value",
    [
        "8GB یا 12GB",
        "8GB+8GB virtual",
        "8 GB - 12 GB",
        "8 GB (up to 16 GB)",
        "8 GB DDR4",
        "8.0.1 GB",
        "0 GB",
        "-8 GB",
        "۸ اینچ",
        [8, 12],
    ],
)
def test_whole_scalar_must_be_unambiguous_even_next_to_a_valid_claim(value):
    attributes, evidence = extract_property_attributes(
        "phone", {"حافظه RAM": value, "ظرفیت رم": "8 GB"}, LABELS
    )

    assert attributes == {"identity_conflicts": ["ram_gb"]}
    assert evidence["ram_gb"]["status"] == "ambiguous"
    assert "value" not in evidence["ram_gb"]
    assert "normalized" not in evidence["ram_gb"]["observations"][0]
    assert evidence["ram_gb"]["observations"][1]["normalized"] == 8


def test_invalid_claim_alone_is_ambiguous():
    attributes, evidence = extract_property_attributes("phone", {"ram_gb": "8/12 GB"}, LABELS)

    assert attributes == {"identity_conflicts": ["ram_gb"]}
    assert evidence["ram_gb"]["status"] == "ambiguous"


@pytest.mark.parametrize("value", ["4", "۰.۱۲۸", 8])
def test_retailer_capacity_without_unit_is_not_assumed_to_be_gigabytes(value):
    attrs, evidence = extract_property_attributes("phone", {"حافظه داخلی": value}, LABELS)
    assert "storage_gb" not in attrs
    assert evidence["storage_gb"]["status"] == "ambiguous"


def test_explicit_label_unit_and_canonical_unit_are_supported():
    attrs, evidence = extract_property_attributes(
        "phone", {"حافظه داخلی (mb)": "128", "ram_gb": 8}, LABELS
    )
    assert attrs == {"storage_gb": 0.125, "ram_gb": 8}
    assert evidence["storage_gb"]["value"] == 0.125


def test_html_and_persian_labels_normalize_but_raw_evidence_is_preserved():
    label, value = "<b>حافظه</b> RAM (رم)", "<span>۸</span>&nbsp;گيگابايت"
    attributes, evidence = extract_property_attributes("phone", {label: value}, LABELS)

    assert attributes == {"ram_gb": 8}
    assert evidence["ram_gb"]["observations"] == [
        {"source": "properties", "label": label, "raw": value, "normalized": 8}
    ]


def test_persian_millimeters_and_centimeters_agree():
    attributes, evidence = extract_property_attributes(
        "watch", {"قطر قاب": "۴۴ میلی متر", "case_mm": "4.4 cm"}, {"case_mm": ["قطر قاب"]}
    )

    assert attributes == {"case_mm": 44}
    assert evidence["case_mm"]["status"] == "observed"


def test_only_requested_fields_are_extracted_or_reported():
    attributes, evidence = extract_property_attributes(
        "phone",
        {"storage_gb": "128 GB", "ram_gb": "8 GB", "package": "standard"},
        {"storage_gb": []},
    )

    assert attributes == {"storage_gb": 128}
    assert set(evidence) == {"storage_gb"}


def test_nonidentity_ambiguity_does_not_create_identity_conflict():
    attributes, evidence = extract_property_attributes(
        "phone", {"refresh_hz": "60-120 Hz"}, {"refresh_hz": []}
    )

    assert attributes == {}
    assert evidence["refresh_hz"]["status"] == "ambiguous"


def test_explicit_false_boolean_is_observed():
    attributes, evidence = extract_property_attributes("audio", {"anc": False}, {"anc": []})

    assert attributes == {"anc": False}
    assert evidence["anc"]["value"] is False


def test_inputs_are_not_mutated_and_evidence_is_detached():
    properties = [{"label": "ram_gb", "value": [8, 12], "source": "spec:memory"}]
    original, labels_before = deepcopy(properties), deepcopy(LABELS)
    _, evidence = extract_property_attributes("phone", properties, LABELS)

    assert properties == original
    assert LABELS == labels_before
    evidence["ram_gb"]["observations"][0]["raw"].append(16)
    assert properties == original


@pytest.mark.parametrize("properties", [None, "8 GB", [{"label": "ram_gb"}]])
def test_malformed_property_input_is_reported(properties):
    with pytest.raises(ValueError):
        extract_property_attributes("phone", properties, LABELS)
