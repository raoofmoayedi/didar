import json
from io import StringIO
from unittest.mock import Mock

import pytest
from django.core.management import call_command

from catalog.models import Category, RetailerProductPage, RetailerVariant, ReviewTask, Source, Store


@pytest.mark.django_db
def test_retry_reviews_excludes_human_old_disabled_and_demo_and_dry_run_is_read_only(monkeypatch):
    category = Category.objects.create(slug="phone", name="Phone")
    selected = []
    for number, changes in enumerate(
        [
            {},
            {"human_verified": True},
            {"is_current": False},
            {"status": "rejected"},
            {"disabled": True},
            {"demo": True},
        ]
    ):
        changes = dict(changes)
        store = Store.objects.create(
            slug=f"store-{number}", name="Store", is_demo=changes.pop("demo", False)
        )
        source = Source.objects.create(
            key=f"source-{number}", store=store, enabled=not changes.pop("disabled", False)
        )
        page = RetailerProductPage.objects.create(
            source=source, external_id="1", url="https://example.com/p"
        )
        variant = RetailerVariant.objects.create(
            page=page,
            external_id="1",
            category=category,
            title="Phone",
            brand="Brand",
            model="Model",
            identity_hash=str(number),
            **{"status": "review", **changes},
        )
        ReviewTask.objects.create(variant=variant, reason="missing_identity")
        selected.append(variant)
    matcher = Mock(return_value=None)
    monkeypatch.setattr("matching.management.commands.retry_reviews.match_variant", matcher)
    output = StringIO()
    call_command("retry_reviews", dry_run=True, stdout=output)
    assert json.loads(output.getvalue())["results"] == [{"variant_id": selected[0].pk}]
    matcher.assert_not_called()
    call_command("retry_reviews", stdout=StringIO())
    assert matcher.call_count == 1
    assert matcher.call_args.args[0].pk == selected[0].pk
    assert matcher.call_args.kwargs == {"use_llm": False}
