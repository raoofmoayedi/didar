"""Operator HTTP contracts on an isolated, explicitly synthetic catalog."""

from copy import deepcopy

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse

from catalog.models import (
    CatalogProduct,
    Category,
    MatchDecision,
    MatchLabel,
    ReviewTask,
    Source,
    Store,
)
from catalog.profiles import identity_key
from ingestion.services import ingest_record
from matching.review import product_token, review_token

pytestmark = pytest.mark.django_db


@pytest.fixture
def case(client):
    category = Category.objects.create(slug="phone", name="موبایل")
    store = Store.objects.create(slug="operator-test", name="Synthetic store")
    source = Source.objects.create(
        store=store, key="operator-test", adapter="inline", base_url="https://store.example"
    )
    attrs = {"storage_gb": 256, "ram_gb": 8, "network": "5g", "package": "standard"}
    record = {
        "external_id": "p1",
        "url": "https://store.example/p1",
        "title": "Synthetic Alpha 5G",
        "brand": "Example",
        "model": "Alpha 5G",
        "category": "phone",
        "attributes": attrs,
        "variants": [{"external_id": "sku1", "price": None}],
        "_parser_version": "synthetic-test",
        "_retailer_evidence": {
            "field_evidence": {
                "package": {
                    "status": "observed",
                    "value": "standard",
                    "observations": [
                        {
                            "source": "synthetic.fixture",
                            "raw": "<script>alert('source')</script> standard",
                        },
                    ],
                }
            }
        },
    }
    variant = ingest_record(source, record)[0]
    product = CatalogProduct.objects.create(
        category=category,
        title="Synthetic Alpha 5G",
        brand="Example",
        model="Alpha 5G",
        attributes=attrs,
        identity_key=identity_key("phone", "Example", "Alpha 5G", attrs),
    )
    task = ReviewTask.objects.create(
        variant=variant, reason="missing_identity", suggested_product=product
    )
    actor = get_user_model().objects.create_user(
        "operator", password="operator-test-password", is_staff=True
    )
    client.force_login(actor)
    return {
        "source": source,
        "record": record,
        "variant": variant,
        "product": product,
        "task": task,
        "actor": actor,
    }


def decision_data(case, action="approve"):
    case["task"].refresh_from_db()
    return {
        "action": action,
        "token": review_token(case["task"]),
        "product": case["product"].pk,
        "candidate_token": product_token(case["product"]),
        "reason": "مقایسهٔ مشخصات در شاهد آزمایشی",
        "evidence_reference": "شاهد مصنوعی آزمون با شناسهٔ ثبت‌شده",
    }


def test_detail_does_not_preselect_suggestion_and_escapes_raw_source(client, case):
    response = client.get(reverse("review_detail", args=[case["task"].pk]))
    assert response.status_code == 200
    assert response.context["selected"] is None
    assert response.context["decision_form"]["product"].value() is None
    assert response.context["evidence"]["snapshot"]["parser_version"] == "synthetic-test"
    html = response.content.decode()
    assert "&lt;script&gt;alert(" in html and "<script>alert(" not in html
    assert "هیچ نامزدی از پیش انتخاب نشده" in html
    assert not MatchDecision.objects.exists()


def test_full_search_selection_and_comparison_are_read_only(client, case):
    url = reverse("review_detail", args=[case["task"].pk])
    response = client.get(url, {"q": f"#{case['product'].pk}", "candidate": case["product"].pk})
    assert response.status_code == 200
    assert response.context["candidate_page"].paginator.count == 1
    assert response.context["selected"].pk == case["product"].pk
    assert response.context["evidence"]["candidates"][0]["rows"]
    assert not MatchDecision.objects.exists() and not MatchLabel.objects.exists()


@pytest.mark.parametrize(
    "field", ["token", "reason", "evidence_reference", "product", "candidate_token"]
)
def test_missing_submission_context_cannot_mutate_and_preserves_explanation(client, case, field):
    data = decision_data(case)
    data.pop(field)
    response = client.post(reverse("review_action", args=[case["task"].pk]), data)
    assert response.status_code == 400
    assert not MatchDecision.objects.exists()
    assert not MatchLabel.objects.exists()
    case["variant"].refresh_from_db()
    assert case["variant"].product_id is None
    if field != "reason":
        assert data["reason"] in response.content.decode()


def test_success_redirects_to_audit_and_duplicate_submission_is_rejected(client, case):
    endpoint = reverse("review_action", args=[case["task"].pk])
    data = decision_data(case)
    response = client.post(endpoint, data)
    assert response.status_code == 302
    assert response.url == reverse("review_detail", args=[case["task"].pk])
    assert MatchDecision.objects.count() == 1
    assert MatchLabel.objects.filter(is_active=True).count() == 1
    assert client.post(endpoint, data).status_code == 400
    assert MatchDecision.objects.count() == 1
    detail = client.get(response.url)
    assert data["reason"] in detail.content.decode()
    assert data["evidence_reference"] in detail.content.decode()


@pytest.mark.parametrize("change", ["candidate", "source_snapshot", "revision"])
def test_stale_displayed_context_is_rejected(client, case, change):
    data = decision_data(case)
    if change == "candidate":
        case["product"].title = "Changed after the operator loaded the page"
        case["product"].save(update_fields=["title"])
    else:
        new_record = deepcopy(case["record"])
        if change == "revision":
            new_record["attributes"]["storage_gb"] = 512
        else:
            new_record["_parser_version"] = "synthetic-changed"
        ingest_record(case["source"], new_record)
    response = client.post(reverse("review_action", args=[case["task"].pk]), data)
    assert response.status_code == 400
    assert not MatchDecision.objects.exists()
    assert not MatchLabel.objects.exists()


def test_deferred_queue_is_separate_and_new_revision_supersedes_old_task(client, case):
    data = decision_data(case, "insufficient_evidence")
    assert client.post(reverse("review_action", args=[case["task"].pk]), data).status_code == 302
    assert client.get(reverse("operations")).context["review_page"].paginator.count == 0
    waiting = client.get(reverse("operations"), {"status": "deferred", "source": case["source"].pk})
    assert waiting.context["review_page"].paginator.count == 1
    assert not MatchLabel.objects.exists()
    revised = deepcopy(case["record"])
    revised["attributes"]["storage_gb"] = 512
    ingest_record(case["source"], revised)
    case["task"].refresh_from_db()
    assert case["task"].status == "superseded"
    assert (
        client.get(reverse("operations"), {"status": "deferred"})
        .context["review_page"]
        .paginator.count
        == 0
    )
    assert (
        client.get(reverse("review_detail", args=[case["task"].pk])).context["can_review"] is False
    )


def test_historical_human_decision_without_actor_is_not_attributed_to_system(client, case):
    decision = MatchDecision.objects.create(
        variant=case["variant"],
        method="human",
        decision="rejected",
        actor=None,
        reason="Historical decision with no recorded actor",
    )
    for url in [
        reverse("operations"),
        reverse("review_detail", args=[case["task"].pk]),
        reverse("decision_detail", args=[decision.pk]),
    ]:
        response = client.get(url)
        assert response.status_code == 200
        assert "اپراتور نامشخص" in response.content.decode()


@pytest.mark.parametrize("query", [{"candidate": "x"}, {"candidate": "9" * 70}, {"q": "x" * 201}])
def test_invalid_search_is_a_client_error_not_a_server_error(client, case, query):
    assert client.get(reverse("review_detail", args=[case["task"].pk]), query).status_code == 400


def test_cross_category_selection_and_post_cannot_bypass_scope(client, case):
    other = Category.objects.create(slug="laptop", name="Laptop")
    case["product"].category = other
    case["product"].save(update_fields=["category"])
    endpoint = reverse("review_detail", args=[case["task"].pk])
    assert client.get(endpoint, {"candidate": case["product"].pk}).status_code == 404
    response = client.post(reverse("review_action", args=[case["task"].pk]), decision_data(case))
    assert response.status_code in {400, 404}
    assert not MatchDecision.objects.exists()


def test_operator_pages_require_staff_and_mutation_requires_csrf(client, case):
    endpoint = reverse("review_detail", args=[case["task"].pk])
    client.logout()
    assert client.get(endpoint).status_code == 302
    ordinary = get_user_model().objects.create_user("ordinary")
    client.force_login(ordinary)
    assert client.get(endpoint).status_code == 403
    assert (
        client.post(
            reverse("review_action", args=[case["task"].pk]), decision_data(case)
        ).status_code
        == 403
    )
    csrf = Client(enforce_csrf_checks=True)
    csrf.force_login(case["actor"])
    assert (
        csrf.post(reverse("review_action", args=[case["task"].pk]), decision_data(case)).status_code
        == 403
    )
    assert not MatchDecision.objects.exists()
