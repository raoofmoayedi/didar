"""HTTP audit of staff screens using an isolated, explicitly synthetic catalog."""

from datetime import timedelta

import pytest
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.urls import reverse

from catalog import models
from ingestion.services import ingest_record
from matching.review import product_token, review_token

pytestmark = pytest.mark.django_db


@pytest.fixture
def staff_catalog(client):
    actor = get_user_model().objects.create_superuser(
        "route-auditor", password="test-only-password"
    )
    client.force_login(actor)
    category = models.Category.objects.create(slug="phone", name="Synthetic phone")
    store = models.Store.objects.create(name="Synthetic store", slug="staff-route-test")
    source = models.Source.objects.create(
        store=store, key="staff-route-test", adapter="inline", base_url="https://shop.example"
    )
    record = {
        "external_id": "test-page",
        "url": "https://shop.example/test-page",
        "title": "Synthetic phone",
        "brand": "example",
        "model": "alpha",
        "category": "phone",
        "attributes": {"storage_gb": 256, "ram_gb": 8, "package": "standard"},
        "variants": [{"external_id": "test-sku", "price": None}],
    }
    variant = ingest_record(source, record)[0]
    product = models.CatalogProduct.objects.create(
        category=category,
        title=record["title"],
        brand=record["brand"],
        model=record["model"],
        attributes=variant.attributes,
        identity_key=variant.identity_hash,
    )
    family = models.ProductFamily.objects.create(
        category=category, title="Synthetic family", brand="example", model="alpha", key="family"
    )
    task = models.ReviewTask.objects.create(variant=variant, reason="Synthetic review")
    decision = models.MatchDecision.objects.create(
        variant=variant, product=product, method="human", decision="rejected", actor=actor
    )
    offer = variant.offers.get()
    observation = offer.observations.get()
    objects = [
        actor,
        Group.objects.create(name="Synthetic group"),
        category,
        store,
        source,
        variant,
        product,
        family,
        task,
        decision,
        variant.page,
        offer,
        observation,
        observation.snapshot,
        models.Report.objects.create(product=product, kind="other", message="Synthetic report"),
        models.CrawlRun.objects.create(source=source),
        models.MerchantDiscoveryRun.objects.create(),
        models.ModelRun.objects.create(version="test", artifact_path="test-only"),
        models.AIResult.objects.create(cache_key="test", model="test", status="unavailable"),
        models.SiteSuggestion.objects.create(
            name="Synthetic suggested shop",
            url="https://admin-route-suggestion.ir/",
            origin="https://admin-route-suggestion.ir",
            domain_key="admin-route-suggestion.ir",
        ),
    ]
    return {
        "objects": {type(obj): obj for obj in objects},
        "actor": actor,
        "task": task,
        "decision": decision,
        "product": product,
        "variant": variant,
        "record": record,
        "source": source,
    }


def test_every_registered_admin_screen_renders_or_explicitly_forbids_add(client, staff_catalog):
    assert set(staff_catalog["objects"]) == set(admin.site._registry)
    for model, model_admin in admin.site._registry.items():
        obj = staff_catalog["objects"][model]
        name = f"admin:{model._meta.app_label}_{model._meta.model_name}"
        for route in ("changelist", "add", "change", "history", "delete"):
            url = reverse(
                f"{name}_{route}", args=[obj.pk] if route in {"change", "history", "delete"} else []
            )
            response = client.get(url)
            forbidden = (
                route == "add"
                and not model_admin.has_add_permission(response.wsgi_request)
                or route == "delete"
                and not model_admin.has_delete_permission(response.wsgi_request, obj)
            )
            assert response.status_code == (403 if forbidden else 200), url


@pytest.mark.parametrize("identity", ["missing", "overflow", "invalid"])
def test_admin_missing_and_malformed_object_ids_do_not_raise(client, staff_catalog, identity):
    identifier = {"missing": "999999", "overflow": "9" * 80, "invalid": "not-an-id"}[identity]
    for model in admin.site._registry:
        name = f"admin:{model._meta.app_label}_{model._meta.model_name}"
        for route in ("change", "history"):
            response = client.get(reverse(f"{name}_{route}", args=[identifier]))
            assert response.status_code in {302, 404}, (model, route, response.status_code)


@pytest.mark.parametrize("identity", ["anonymous", "ordinary", "staff"])
def test_review_endpoints_enforce_access(client, staff_catalog, identity):
    client.logout()
    if identity != "anonymous":
        actor = get_user_model().objects.create_user("other", is_staff=identity == "staff")
        client.force_login(actor)
    for name, obj, method in [
        ("review_detail", "task", "get"),
        ("review_action", "task", "post"),
        ("decision_detail", "decision", "get"),
        ("undo_match", "decision", "post"),
    ]:
        response = getattr(client, method)(reverse(name, args=[staff_catalog[obj].pk]))
        expected = (
            302
            if identity == "anonymous"
            else 403
            if identity == "ordinary"
            else 200
            if method == "get"
            else 400
        )
        assert response.status_code == expected, name
    assert models.MatchDecision.objects.count() == 1


@pytest.mark.parametrize("identifier", [999999, 10**80])
def test_review_missing_or_oversized_ids_are_not_server_errors(client, staff_catalog, identifier):
    for name, method in [
        ("review_detail", "get"),
        ("review_action", "post"),
        ("decision_detail", "get"),
        ("undo_match", "post"),
    ]:
        assert getattr(client, method)(reverse(name, args=[identifier])).status_code == 404


@pytest.mark.parametrize(
    "query",
    [{"page": "garbage"}, {"page": "9" * 80}, {"history_page": "9" * 80}, {"q": "[.*+\\"}],
)
def test_review_pagination_and_literal_search_are_safe(client, staff_catalog, query):
    response = client.get(reverse("review_detail", args=[staff_catalog["task"].pk]), query)
    assert response.status_code == 200


@pytest.mark.parametrize("product", ["not-a-number", "9" * 80])
def test_invalid_posted_candidate_is_rejected_without_a_decision(client, staff_catalog, product):
    response = client.post(
        reverse("review_action", args=[staff_catalog["task"].pk]),
        {
            "action": "approve",
            "token": review_token(staff_catalog["task"]),
            "product": product,
            "candidate_token": product_token(staff_catalog["product"]),
            "reason": "Synthetic decision reason",
            "evidence_reference": "Synthetic evidence reference",
        },
    )
    assert response.status_code == 400
    assert response.context["decision_form"].has_error("product")
    assert models.MatchDecision.objects.count() == 1
    staff_catalog["variant"].refresh_from_db()
    assert staff_catalog["variant"].product_id is None


def test_review_endpoints_reject_wrong_http_methods(client, staff_catalog):
    for name, obj, method in [
        ("review_detail", "task", "post"),
        ("review_action", "task", "get"),
        ("decision_detail", "decision", "post"),
        ("undo_match", "decision", "get"),
    ]:
        response = getattr(client, method)(reverse(name, args=[staff_catalog[obj].pk]))
        assert response.status_code == 405
    assert models.MatchDecision.objects.count() == 1


@pytest.mark.parametrize("status", [[], {}, ["observed"]])
def test_imported_non_scalar_claim_status_remains_inspectable(client, staff_catalog, status):
    record = staff_catalog["record"]
    record["_retailer_evidence"] = {
        "field_evidence": {"storage_gb": {"status": status, "value": 256}}
    }
    previous = staff_catalog["variant"].offers.get().last_seen_at
    ingest_record(staff_catalog["source"], record, observed_at=previous + timedelta(seconds=1))
    response = client.get(reverse("review_detail", args=[staff_catalog["task"].pk]))
    assert response.status_code == 200
    field = next(
        row for row in response.context["evidence"]["fields"] if row["key"] == "storage_gb"
    )
    assert field["status"] == "ambiguous"
    assert response.context["evidence"]["snapshot"] is not None
