from unittest.mock import Mock

import pytest

from catalog.services import compare_intent


def test_compare_intent_selects_only_registered_fields(monkeypatch):
    fields = {
        "price": {"label": "قیمت", "recorded_for": 2},
        "ram_gb": {"label": "رم", "recorded_for": 1},
    }

    def inference(payload, system, validate, schema, **kwargs):
        assert payload["available_fields"] == fields
        assert schema["properties"]["requested_fields"]["items"]["enum"] == list(fields)
        assert kwargs["name"] == "search_compare"
        for invalid in (
            {"fields": ["gpu"], "missing_requested": False},
            {"fields": ["ram_gb", "ram_gb"], "missing_requested": False},
            {"fields": ["price"], "missing_requested": "yes"},
            {"fields": ["price"], "winner": "A", "missing_requested": False},
        ):
            with pytest.raises(ValueError):
                validate(invalid)
        return validate({"requested_fields": ["ram_gb"], "missing_requested": True})

    mock = Mock(side_effect=inference)
    monkeypatch.setattr(compare_intent, "_search_inference", mock)
    assert compare_intent.interpret_comparison("فقط رم", "laptop", fields) == {
        "fields": ["ram_gb"],
        "missing_requested": True,
    }
    assert compare_intent.interpret_comparison("", "laptop", fields) == {}
    assert compare_intent.interpret_comparison("a" * 201, "laptop", fields) == {}
    assert mock.call_count == 1
