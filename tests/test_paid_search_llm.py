import json
from unittest.mock import MagicMock, Mock

import pytest
from django.core.cache import cache

from catalog.services import query_intent, search_relay
from matching.llm import AdjudicationUnavailable, _configuration, request_structured_json


@pytest.fixture
def paid_settings(settings):
    settings.LLM_API_KEY = "test-only"
    settings.LLM_PROVIDER = "auto"
    settings.LLM_BASE_URL = "https://openrouter.ai/api/v1"
    settings.LLM_MODEL = "google/gemma:free"
    settings.LLM_RESPONSE_FORMAT = "json_schema"
    settings.SEARCH_LLM_ENABLED = True
    settings.SEARCH_LLM_ALLOW_REMOTE = True
    settings.SEARCH_LLM_ALLOW_PAID = True
    settings.SEARCH_LLM_MODEL = "qwen/qwen3.5-flash-02-23"
    settings.SEARCH_LLM_PAID_DAILY_LIMIT = 100
    settings.SEARCH_LLM_TIMEOUT = 3
    return settings


def test_paid_model_is_search_only_and_requires_explicit_opt_in(paid_settings):
    assert _configuration(free_only=True, search=True)[1] == paid_settings.SEARCH_LLM_MODEL
    assert _configuration(free_only=True)[1].endswith(":free")
    paid_settings.LLM_MODEL = paid_settings.SEARCH_LLM_MODEL
    with pytest.raises(AdjudicationUnavailable, match="llm_free_model_required"):
        _configuration(free_only=True)
    paid_settings.SEARCH_LLM_ALLOW_PAID = False
    with pytest.raises(AdjudicationUnavailable, match="llm_free_model_required"):
        _configuration(free_only=True, search=True)


def test_orphan_relay_subscription_does_not_delay_search(monkeypatch):
    client = MagicMock()
    client.__enter__.return_value = client
    client.pubsub_numsub.return_value = [(search_relay.CHANNEL, 1)]
    client.exists.return_value = 0
    monkeypatch.setattr(search_relay, "connection", lambda: client)
    assert search_relay.relay_request(
        payload={"query": "phone"}, system="test", schema={}, name="search_controls",
        model="test", max_tokens=10, timeout=5, paid=True,
    ) is None
    client.publish.assert_not_called()


def test_paid_search_has_provider_price_caps_and_nonreasoning(paid_settings, monkeypatch):
    response = Mock(status_code=200)
    response.iter_content.return_value = [
        json.dumps(
            {"choices": [{"message": {"content": "{}"}}], "usage": {"total_tokens": 1}}
        ).encode()
    ]
    post = Mock(return_value=response)
    monkeypatch.setattr("matching.llm.requests.post", post)
    configuration = _configuration(free_only=True, search=True)
    request_structured_json(
        configuration,
        {},
        "test",
        lambda value: value,
        {},
        schema_name="search_controls",
        paid_search=True,
    )
    body = post.call_args.kwargs["json"]
    assert body["provider"]["max_price"] == {
        "prompt": 0.10,
        "completion": 0.35,
        "request": 0,
        "image": 0,
    }
    assert body["reasoning"] == {"enabled": False}
    request_structured_json(
        configuration,
        {},
        "test",
        lambda value: value,
        {},
        schema_name="product_identity",
        paid_search=True,
    )
    assert post.call_args.kwargs["json"]["provider"]["max_price"]["prompt"] == 0


def test_paid_search_quota_blocks_new_requests_but_allows_cached_result(paid_settings, monkeypatch):
    paid_settings.SEARCH_LLM_PAID_DAILY_LIMIT = 1
    cache.clear()
    query_intent._paid_usage_cache.clear()
    result = {"sort": "", "sort_phrase": "", "budget": {}}
    call = Mock(return_value=(result, 5))
    monkeypatch.setattr(query_intent, "request_structured_json", call)
    try:
        assert query_intent.interpret_search_controls("query one") == result
        assert query_intent.interpret_search_controls("query one") == result
        assert query_intent.interpret_search_controls("query two") == {}
        assert call.call_count == 1
    finally:
        cache.clear()
        query_intent._paid_usage_cache.clear()


def test_unavailable_direct_search_uses_private_worker_and_validates(paid_settings, monkeypatch):
    paid_settings.SEARCH_LLM_RELAY_ENABLED = True
    paid_settings.SEARCH_LLM_TIMEOUT = 5
    cache.clear()
    reserve = Mock(return_value=True)
    direct = Mock(side_effect=AdjudicationUnavailable("llm_access_denied"))
    relay = Mock(return_value={"example": "ok"})
    monkeypatch.setattr(query_intent, "reserve_paid", reserve)
    monkeypatch.setattr(query_intent, "request_structured_json", direct)
    monkeypatch.setattr(query_intent, "relay_request", relay)
    validate = Mock(return_value={"checked": True})
    try:
        for query in ("first", "second"):
            assert query_intent._search_inference(
                {"query": query}, "prompt", validate, {}, name="search_controls", max_tokens=100
            ) == {"checked": True}
        assert direct.call_count == 1
        assert reserve.call_count == 1
        assert relay.call_count == 2
        assert validate.call_count == 2
    finally:
        cache.clear()


def test_private_worker_invalid_result_returns_normal_fallback(paid_settings, monkeypatch):
    paid_settings.SEARCH_LLM_RELAY_ENABLED = True
    cache.clear()
    monkeypatch.setattr(query_intent, "reserve_paid", Mock(return_value=True))
    monkeypatch.setattr(
        query_intent,
        "request_structured_json",
        Mock(side_effect=AdjudicationUnavailable("offline")),
    )
    monkeypatch.setattr(query_intent, "relay_request", Mock(return_value={"invalid": 1}))
    try:
        assert (
            query_intent._search_inference(
                {"query": "example"},
                "prompt",
                Mock(side_effect=ValueError),
                {},
                name="search_controls",
                max_tokens=100,
            )
            == {}
        )
    finally:
        cache.clear()
