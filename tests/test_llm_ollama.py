"""Local inference obeys the same evidence policy and CPU-only request limits."""

import json
from unittest.mock import Mock

import pytest

from catalog.models import AIResult, CatalogProduct, Category, Source, Store
from ingestion.services import ingest_record
from matching.llm import (
    AdjudicationUnavailable,
    _configuration,
    adjudicate,
    extract_identity_evidence,
    suggest_identity_label_mappings,
)
from matching.llm_evidence import extraction_payload
from matching.llm_label_mapping import label_mapping_payload


@pytest.fixture(params=["ollama", "llama_cpp"])
def local_configuration(settings, request):
    settings.LLM_PROVIDER = request.param
    settings.LLM_API_KEY = ""
    settings.LLM_BASE_URL = "http://localhost:11434/v1"
    settings.LLM_MODEL = "qwen3:4b"
    settings.LLM_RESPONSE_FORMAT = "json_schema"
    settings.LLM_LOCAL_TIMEOUT = "180"
    return settings


@pytest.fixture
def local_variant(db):
    Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(slug="local-shop", name="Shop", website="https://shop.example")
    source = Source.objects.create(
        store=store, key="local-source", base_url=store.website, adapter="inline"
    )
    record = {
        "external_id": "phone-page",
        "url": "https://shop.example/product/phone",
        "category": "phone",
        "title": "Nova One",
        "brand": "nova",
        "model": "one",
        "attributes": {"حافظه داخلی": "۲۵۶ گیگابایت", "نوع بسته بندی": "استاندارد"},
        "variants": [
            {
                "external_id": "sku",
                "price": 100,
                "currency": "IRT",
                "_selected_properties": [
                    {
                        "label": "Handset provisioning authorization",
                        "raw_label": "Handset provisioning authorization",
                        "value": "registered",
                        "source": "fixture.selected_property",
                    }
                ],
            }
        ],
    }
    return ingest_record(source, record)[0]


def local_response(result, **overrides):
    body = {
        "model": "qwen3:4b",
        "message": {"role": "assistant", "content": json.dumps(result, ensure_ascii=False)},
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 12,
        "eval_count": 8,
        **overrides,
    }
    response = Mock(status_code=200)
    response.iter_content.return_value = [json.dumps(body, ensure_ascii=False).encode()]
    return response


def mock_local_session(monkeypatch, response):
    session = Mock()
    session.post.return_value = response
    monkeypatch.setattr("matching.llm.requests.Session", Mock(return_value=session))
    monkeypatch.setattr(
        "matching.llm.requests.post",
        Mock(side_effect=AssertionError("Local inference must not use the remote HTTP client")),
    )
    return session


def test_ollama_native_extraction_is_cached_and_cpu_only(
    local_variant, local_configuration, monkeypatch
):
    # A previously configured remote key must never be sent to the local server.
    local_configuration.LLM_API_KEY = "remote-secret-placeholder"
    _, claims, _ = extraction_payload(local_variant)
    response = local_response({"claims": list(claims.values())})
    session = mock_local_session(monkeypatch, response)
    first, key = extract_identity_evidence(local_variant)
    assert first["fields"] == {"storage_gb": 256, "package": "standard"}
    assert extract_identity_evidence(local_variant) == (first, key)
    assert session.post.call_count == 1
    assert session.trust_env is False
    args, kwargs = session.post.call_args
    assert args == ("http://127.0.0.1:11434/api/chat",)
    assert kwargs["headers"] == {"Content-Type": "application/json"}
    assert kwargs["allow_redirects"] is False
    assert kwargs["stream"] is True
    assert kwargs["timeout"] == (5, 180)
    body = kwargs["json"]
    assert body["options"] == {
        "temperature": 0,
        "num_gpu": 0,
        "num_predict": 1500,
        "num_ctx": 8192,
    }
    assert body["think"] is False and body["stream"] is False
    assert body["format"]["required"] == ["claims"]
    assert AIResult.objects.get(cache_key=key).tokens == 20
    assert not CatalogProduct.objects.exists()
    response.close.assert_called_once()
    session.close.assert_called_once()


def test_ollama_supports_label_mapping_without_key(local_variant, local_configuration, monkeypatch):
    _, claims, context = label_mapping_payload(local_variant, ["registration"])
    assert len(claims) == 1
    response = local_response({"mappings": list(claims.values())})
    session = mock_local_session(monkeypatch, response)
    first, key = suggest_identity_label_mappings(local_variant, ["registration"])
    assert first == {"mappings": list(claims.values()), "source": context}
    assert AIResult.objects.get(cache_key=key).status == "valid"
    assert session.post.call_args.kwargs["json"]["format"]["required"] == ["mappings"]


def test_ollama_adjudication_supports_json_object_format(
    local_variant, local_configuration, monkeypatch
):
    local_configuration.LLM_RESPONSE_FORMAT = "json_object"
    result = {
        "decision": "unsure",
        "candidate_id": None,
        "confidence": 0.3,
        "evidence": ["Missing registration"],
    }
    session = mock_local_session(monkeypatch, local_response(result))
    actual, key = adjudicate(local_variant, [local_variant])
    assert actual == result
    assert AIResult.objects.get(cache_key=key).status == "valid"
    assert session.post.call_args.kwargs["json"]["format"] == "json"


@pytest.mark.parametrize(
    "overrides",
    [{"done": False}, {"done_reason": "length"}, {"done_reason": "error"}, {"done_reason": None}],
)
def test_ollama_incomplete_response_is_rejected(
    local_variant, local_configuration, monkeypatch, overrides
):
    response = local_response({"claims": []}, **overrides)
    mock_local_session(monkeypatch, response)
    with pytest.raises(AdjudicationUnavailable, match="llm_provider_error_or_invalid_schema"):
        extract_identity_evidence(local_variant)
    assert AIResult.objects.get().status == "invalid"
    assert not CatalogProduct.objects.exists()


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://192.168.1.50:11434",
        "https://localhost:11434",
        "http://localhost:11434/proxy",
        "http://localhost:11434?redirect=1",
        "http://username@localhost:11434",
        "http://127.0.0.1:0",
        "http://ollama.example:11434",
    ],
)
def test_ollama_requires_loopback_endpoint(local_configuration, endpoint):
    local_configuration.LLM_BASE_URL = endpoint
    with pytest.raises(AdjudicationUnavailable, match="llm_endpoint_invalid"):
        _configuration(free_only=True)


@pytest.mark.parametrize("model", ["gpt-oss:120b-cloud", "qwen-coder-cloud", "qwen3:cloud"])
def test_ollama_rejects_cloud_models(local_configuration, model):
    local_configuration.LLM_MODEL = model
    with pytest.raises(AdjudicationUnavailable, match="llm_local_model_required"):
        _configuration(free_only=True)


def test_ollama_requires_explicit_provider_opt_in(local_configuration):
    local_configuration.LLM_PROVIDER = "auto"
    local_configuration.LLM_API_KEY = "placeholder"
    with pytest.raises(AdjudicationUnavailable, match="llm_free_provider_required"):
        _configuration(free_only=True)


@pytest.mark.parametrize("timeout", ["inf", "nan", "oops", 0, 901])
def test_ollama_requires_bounded_timeout(local_configuration, timeout):
    local_configuration.LLM_LOCAL_TIMEOUT = timeout
    with pytest.raises(AdjudicationUnavailable, match="llm_timeout_invalid"):
        _configuration(free_only=True)


def test_local_runtime_cache_namespaces_are_distinct(
    local_variant, local_configuration, monkeypatch
):
    _, claims, _ = extraction_payload(local_variant)
    session = mock_local_session(monkeypatch, local_response({"claims": list(claims.values())}))
    local_configuration.LLM_PROVIDER = "ollama"
    first, first_key = extract_identity_evidence(local_variant)
    local_configuration.LLM_PROVIDER = "llama_cpp"
    second, second_key = extract_identity_evidence(local_variant)
    assert first == second
    assert first_key != second_key
    assert session.post.call_count == 2
    assert AIResult.objects.filter(status="valid").count() == 2
