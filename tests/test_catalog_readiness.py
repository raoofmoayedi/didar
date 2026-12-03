import json
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from catalog.models import (
    Category,
    MatchDecision,
    RetailerProductPage,
    RetailerVariant,
    Source,
    Store,
)
from matching.readiness import catalog_readiness

pytestmark = pytest.mark.django_db


@pytest.fixture
def variant_factory():
    category = Category.objects.create(name="Phone", slug="phone")

    def create(key, **changes):
        store = Store.objects.create(name=key, slug=key)
        source = Source.objects.create(store=store, key=key, base_url=f"https://{key}.example")
        page = RetailerProductPage.objects.create(
            source=source, external_id=key, url=source.base_url + "/one"
        )
        return RetailerVariant.objects.create(
            page=page,
            category=category,
            external_id=key,
            brand="Samsung",
            model="Galaxy A56 5G",
            title="Samsung Galaxy A56 5G",
            identity_hash=key,
            attributes={"storage_gb": 256, "ram_gb": 8, "network": "5g", **changes},
        )

    return create


def test_missing_package_produces_review_priority_without_approving_or_inventing_data(
    variant_factory,
):
    a, b = variant_factory("first"), variant_factory("second")
    before = list(RetailerVariant.objects.values())
    report = catalog_readiness(category="phone")
    assert report["missing_fields"] == {"package": 2}
    assert report["candidate_group_count"] == 1
    assert report["candidate_groups"][0]["store_count"] == 2
    assert report["candidate_groups"][0]["status"] == "candidate_review_only"
    assert report["comparable_products"] == 0
    assert not report["candidate_groups_are_confirmed_matches"]
    assert list(RetailerVariant.objects.values()) == before
    assert not MatchDecision.objects.exists()
    assert {p["variant_id"] for p in report["candidate_groups"][0]["pages"]} == {a.pk, b.pk}


@pytest.mark.parametrize(
    "changes",
    [
        {"storage_gb": 128},
        {"ram_gb": 12},
        {"network": "4g"},
        {"network": None},
        {"identity_conflicts": ["ram_gb"]},
        {"authenticity": "replica"},
    ],
)
def test_incompatible_or_incomplete_hardware_is_not_grouped(variant_factory, changes):
    variant_factory("first")
    variant_factory("second", **changes)
    assert catalog_readiness()["candidate_group_count"] == 0


def test_inactive_demo_and_old_variants_do_not_inflate_readiness(variant_factory):
    a, b, c, d = [variant_factory(key) for key in ("live", "disabled", "demo", "old")]
    Source.objects.filter(pk=b.page.source_id).update(enabled=False)
    Store.objects.filter(pk=c.page.source.store_id).update(is_demo=True)
    RetailerVariant.objects.filter(pk=d.pk).update(is_current=False)
    assert catalog_readiness()["current_variants"] == 1
    assert catalog_readiness()["sources"][0]["source"] == a.page.source.key


def test_readiness_gate_fails_honestly_when_only_unconfirmed_candidates_exist(variant_factory):
    variant_factory("first")
    variant_factory("second")
    stdout = StringIO()
    with pytest.raises(CommandError, match="No products"):
        call_command("catalog_readiness", require_comparable=True, stdout=stdout)
    assert json.loads(stdout.getvalue())["comparable_products"] == 0


@pytest.mark.parametrize("options", [{"category": "invalid"}, {"limit": 0}, {"limit": 51}])
def test_invalid_readiness_scope_is_rejected(options):
    with pytest.raises(CommandError):
        call_command("catalog_readiness", **options)
