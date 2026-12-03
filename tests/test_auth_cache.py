"""Private staff responses must not be retained by HTTP caches after logout."""

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from catalog.models import (
    Category,
    MatchDecision,
    RetailerProductPage,
    RetailerVariant,
    ReviewTask,
    Source,
    Store,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def staff_pages(client):
    actor = get_user_model().objects.create_user("cache-test-operator", is_staff=True)
    client.force_login(actor)
    category = Category.objects.create(slug="phone", name="Synthetic phone category")
    store = Store.objects.create(slug="cache-test-store", name="Synthetic cache test store")
    source = Source.objects.create(
        store=store, key="cache-test-source", adapter="inline", base_url="https://cache.example"
    )
    page = RetailerProductPage.objects.create(
        source=source, external_id="page-1", url="https://cache.example/product/1"
    )
    variant = RetailerVariant.objects.create(
        page=page,
        external_id="variant-1",
        category=category,
        title="Synthetic cache test product",
        brand="Example",
        model="Cache test",
        identity_hash="cache-test-identity",
    )
    task = ReviewTask.objects.create(variant=variant, reason="Synthetic cache test review")
    decision = MatchDecision.objects.create(
        variant=variant, actor=actor, method="operator", decision="defer"
    )
    return {
        "operations": reverse("operations"),
        "review_detail": reverse("review_detail", args=[task.pk]),
        "decision_detail": reverse("decision_detail", args=[decision.pk]),
    }


def assert_private_response(response):
    directives = set(response["Cache-Control"].split(", "))
    assert {"private", "no-store", "no-cache", "max-age=0", "must-revalidate"} <= directives
    assert response.has_header("Expires")


@pytest.mark.parametrize("route", ["operations", "review_detail", "decision_detail"])
def test_staff_pages_are_not_cacheable(client, staff_pages, route):
    response = client.get(staff_pages[route])
    assert response.status_code == 200
    assert_private_response(response)


@pytest.mark.parametrize("route", ["operations", "review_detail", "decision_detail"])
def test_logged_out_staff_pages_require_login_without_cache(client, staff_pages, route):
    client.logout()
    url = staff_pages[route]
    response = client.get(url)
    assert response.status_code == 302
    assert response.url == f"{reverse('login')}?next={url}"
    assert_private_response(response)
