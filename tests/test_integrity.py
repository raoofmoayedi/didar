"""Append-only evidence, database uniqueness, and audit admin permissions."""

import pytest
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.test import RequestFactory
from django.urls import reverse

from catalog.models import (
    AIResult,
    CatalogProduct,
    Category,
    MatchDecision,
    ModelRun,
    Offer,
    PageSnapshot,
    PriceRecord,
    ProductFamily,
    RetailerProductPage,
    RetailerVariant,
    Source,
    Store,
)
from catalog.profiles import identity_key
from matching.services import approve_match, undo_decision


@pytest.fixture
def evidence(db):
    category = Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(slug="integrity-store", name="Integrity")
    source = Source.objects.create(store=store, key="integrity-source")
    page = RetailerProductPage.objects.create(
        source=source, external_id="page-1", url="https://example.com/phone"
    )
    variant = RetailerVariant.objects.create(
        page=page,
        external_id="variant-1",
        category=category,
        title="Samsung Galaxy S24",
        brand="Samsung",
        model="Galaxy S24",
        identity_hash="identity-1",
        attributes={"storage_gb": 256, "package": "standard"},
    )
    offer = Offer.objects.create(variant=variant, seller=store, price_toman=50000000)
    snapshot = PageSnapshot.objects.create(
        page=page, content_hash="content-1", raw_data={"price": {"value": 50000000}}
    )
    observation = PriceRecord.objects.create(
        offer=offer,
        snapshot=snapshot,
        price_toman=50000000,
        availability="in_stock",
        event_key="observation-1",
        conditions={"condition": "new"},
    )
    return {
        "snapshot": snapshot,
        "observation": observation,
        "page": page,
        "variant": variant,
        "offer": offer,
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "kind,field,value",
    [
        ("snapshot", "content_hash", "replaced"),
        ("snapshot", "parser_version", "changed"),
        ("snapshot", "raw_data", {"price": 1}),
        ("observation", "price_toman", 1),
        ("observation", "snapshot_id", None),
        ("observation", "conditions", {"condition": "used"}),
        ("observation", "event_key", "replaced"),
    ],
)
def test_existing_history_save_rejects_changed_fields(evidence, kind, field, value):
    record = evidence[kind]
    original = getattr(record, field)
    setattr(record, field, value)
    with pytest.raises(ValidationError, match="immutable"):
        record.save()
    record.refresh_from_db()
    assert getattr(record, field) == original


@pytest.mark.django_db
def test_nested_json_and_deferred_model_edits_are_immutable(evidence):
    snapshot = evidence["snapshot"]
    snapshot.raw_data["price"]["value"] = 1
    with pytest.raises(ValidationError):
        snapshot.save(update_fields=["raw_data"])
    deferred = PageSnapshot.objects.only("pk").get(pk=snapshot.pk)
    deferred.save()  # Loading deferred values does not change history.
    deferred.raw_data["price"]["value"] = 2
    with pytest.raises(ValidationError):
        deferred.save()
    assert PageSnapshot.objects.get(pk=snapshot.pk).raw_data["price"]["value"] == 50000000


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["snapshot", "observation"])
def test_unchanged_saves_and_get_or_create_preserve_history(evidence, kind):
    record = evidence[kind]
    record.save()
    fetched = type(record).objects.get(pk=record.pk)
    fetched.save()
    existing, created = type(record).objects.get_or_create(pk=record.pk)
    assert not created and existing.pk == record.pk


@pytest.mark.django_db
@pytest.mark.parametrize(
    "kind,field,value", [("snapshot", "parser_version", "other"), ("observation", "price_toman", 2)]
)
def test_queryset_update_bulk_update_and_update_or_create_are_guarded(evidence, kind, field, value):
    record = evidence[kind]
    queryset = type(record).objects.filter(pk=record.pk)
    with pytest.raises(ValidationError):
        queryset.update(**{field: value})
    setattr(record, field, value)
    with pytest.raises(ValidationError):
        type(record).objects.bulk_update([record], [field])
    with pytest.raises(ValidationError):
        type(record).objects.update_or_create(pk=record.pk, defaults={field: value})


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["snapshot", "observation"])
def test_instance_and_queryset_deletion_and_pk_reassignment_are_guarded(evidence, kind):
    record = evidence[kind]
    original_pk = record.pk
    with pytest.raises(ValidationError):
        record.delete()
    with pytest.raises(ValidationError):
        type(record).objects.filter(pk=record.pk).delete()
    record.pk = None
    with pytest.raises(ValidationError):
        record.save()
    assert type(record).objects.filter(pk=original_pk).exists()


@pytest.mark.django_db
def test_normal_bulk_append_allowed_but_upsert_is_forbidden(evidence):
    snapshot = PageSnapshot(
        page=evidence["page"], content_hash="content-2", raw_data={"new": "evidence"}
    )
    assert PageSnapshot.objects.bulk_create([snapshot])[0].pk
    snapshot.parser_version = "changed"
    with pytest.raises(ValidationError):
        snapshot.save()
    with pytest.raises(ValidationError):
        PageSnapshot.objects.bulk_create(
            [
                PageSnapshot(
                    page=evidence["page"], content_hash="content-1", raw_data={"overwrite": True}
                )
            ],
            update_conflicts=True,
            unique_fields=["page", "content_hash"],
            update_fields=["raw_data"],
        )
    assert PageSnapshot.objects.get(content_hash="content-1").raw_data == {
        "price": {"value": 50000000}
    }


@pytest.mark.django_db
def test_parent_deletes_are_protected_without_cascading_evidence(evidence):
    with pytest.raises(ProtectedError):
        evidence["page"].delete()
    with pytest.raises(ProtectedError):
        evidence["offer"].delete()
    assert PageSnapshot.objects.count() == PriceRecord.objects.count() == 1


@pytest.mark.django_db
def test_snapshot_content_and_current_variant_constraints_are_enforced_by_database(evidence):
    with pytest.raises(IntegrityError), transaction.atomic():
        PageSnapshot.objects.create(page=evidence["page"], content_hash="content-1")
    current = evidence["variant"]
    values = dict(
        page=current.page,
        external_id=current.external_id,
        category=current.category,
        title=current.title,
        brand=current.brand,
        model=current.model,
        attributes=current.attributes,
        identity_hash="identity-2",
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        RetailerVariant.objects.create(revision=2, **values)
    current.is_current = False
    current.save(update_fields=["is_current"])
    replacement = RetailerVariant.objects.create(revision=2, **values)
    RetailerVariant.objects.create(revision=3, is_current=False, **values)
    assert (
        RetailerVariant.objects.filter(
            page=current.page, external_id=current.external_id, is_current=True
        ).get()
        == replacement
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        RetailerVariant.objects.filter(pk=current.pk).update(is_current=True)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "model", [PageSnapshot, PriceRecord, MatchDecision, AIResult, ModelRun, Offer]
)
def test_audit_admin_is_read_only_even_for_superuser(model):
    user = get_user_model().objects.create_superuser(
        username="audit-admin", password="test-admin-password"
    )
    request = RequestFactory().get("/admin/")
    request.user = user
    model_admin = admin.site._registry[model]
    assert model_admin.has_view_permission(request)
    assert not model_admin.has_add_permission(request)
    assert not model_admin.has_change_permission(request)
    assert not model_admin.has_delete_permission(request)
    assert model_admin.get_actions(request) == {}
    assert set(model_admin.get_readonly_fields(request)) == {
        field.name for field in model._meta.concrete_fields
    }


@pytest.mark.django_db
def test_admin_audit_view_works_but_forged_post_is_denied(evidence, client):
    user = get_user_model().objects.create_superuser(
        username="audit-viewer", password="test-admin-password"
    )
    client.force_login(user)
    url = reverse("admin:catalog_pagesnapshot_change", args=[evidence["snapshot"].pk])
    assert client.get(url).status_code == 200
    assert client.post(url, {"content_hash": "changed"}).status_code == 403
    assert PageSnapshot.objects.get().content_hash == "content-1"


@pytest.mark.django_db
def test_product_admin_blocks_identity_edits_but_allows_display_metadata(evidence, client):
    variant = evidence["variant"]
    product = CatalogProduct.objects.create(
        category=variant.category,
        title=variant.title,
        brand=variant.brand,
        model=variant.model,
        attributes=variant.attributes,
        identity_key=identity_key(
            variant.category.slug, variant.brand, variant.model, variant.attributes
        ),
    )
    user = get_user_model().objects.create_superuser(
        username="product-admin", password="test-admin-password"
    )
    client.force_login(user)
    url = reverse("admin:catalog_catalogproduct_change", args=[product.pk])
    assert client.get(url).status_code == 200
    for field, value in [
        ("attributes", '{"storage_gb":512}'),
        ("brand", "Other"),
        ("identity_key", "changed"),
        ("is_active", "false"),
    ]:
        assert client.post(url, {"title": product.title, field: value}).status_code == 403
    product.refresh_from_db()
    assert (
        product.attributes["storage_gb"] == 256
        and product.brand == variant.brand
        and product.is_active
    )
    assert (
        client.post(
            url,
            {
                "title": "Updated display title",
                "description": "Display description",
                "image_url": "",
            },
        ).status_code
        == 302
    )
    product.refresh_from_db()
    assert product.title == "Updated display title" and product.attributes == variant.attributes
    assert client.get(reverse("admin:catalog_catalogproduct_add")).status_code == 403
    assert (
        client.post(
            reverse("admin:catalog_catalogproduct_delete", args=[product.pk]), {"post": "yes"}
        ).status_code
        == 403
    )


@pytest.mark.django_db
def test_variant_admin_blocks_revision_identity_and_membership_bypass(evidence, client):
    variant = evidence["variant"]
    user = get_user_model().objects.create_superuser(
        username="variant-admin", password="test-admin-password"
    )
    client.force_login(user)
    url = reverse("admin:catalog_retailervariant_change", args=[variant.pk])
    response = client.get(url)
    assert response.status_code == 200
    assert "رکورد منبع" in response.content.decode()
    for field, value in [
        ("attributes", '{"storage_gb":512}'),
        ("revision", "99"),
        ("identity_hash", "changed"),
        ("status", "matched"),
        ("human_verified", "true"),
        ("product_id", "1"),
        ("is_current", "false"),
    ]:
        assert client.post(url, {"title": variant.title, field: value}).status_code == 403
    assert (
        client.post(url, {"title": "Corrected display title", "image_url": ""}).status_code == 302
    )
    variant.refresh_from_db()
    assert (
        variant.title == "Corrected display title" and variant.revision == 1 and variant.is_current
    )
    assert (
        variant.attributes["storage_gb"] == 256
        and not variant.human_verified
        and variant.product_id is None
    )
    assert variant.status == "unmatched" and variant.identity_hash == "identity-1"
    assert client.get(reverse("admin:catalog_retailervariant_add")).status_code == 403
    assert (
        client.post(
            reverse("admin:catalog_retailervariant_delete", args=[variant.pk]), {"post": "yes"}
        ).status_code
        == 403
    )


@pytest.mark.django_db
def test_offer_admin_cannot_change_price_without_observation(evidence, client):
    user = get_user_model().objects.create_superuser(
        username="offer-admin", password="test-admin-password"
    )
    client.force_login(user)
    offer = evidence["offer"]
    url = reverse("admin:catalog_offer_change", args=[offer.pk])
    assert client.get(url).status_code == 200
    assert client.post(url, {"price_toman": "1", "availability": "out_of_stock"}).status_code == 403
    offer.refresh_from_db()
    assert offer.price_toman == evidence["observation"].price_toman == 50000000
    assert offer.availability == "in_stock" and PriceRecord.objects.count() == 1


@pytest.mark.django_db
def test_source_config_remains_editable_for_corrections():
    user = get_user_model().objects.create_superuser(
        username="source-admin", password="test-admin-password"
    )
    request = RequestFactory().get("/admin/")
    request.user = user
    model_admin = admin.site._registry[Source]
    assert model_admin.has_change_permission(request) and model_admin.has_add_permission(request)
    assert "config" not in model_admin.get_readonly_fields(request)


@pytest.mark.django_db
def test_read_only_decision_admin_does_not_block_service_undo(evidence):
    variant = evidence["variant"]
    product = CatalogProduct.objects.create(
        category=variant.category,
        title=variant.title,
        brand=variant.brand,
        model=variant.model,
        attributes=variant.attributes,
        identity_key=identity_key(
            variant.category.slug, variant.brand, variant.model, variant.attributes
        ),
    )
    decision = approve_match(variant, product)
    undo = undo_decision(decision)
    decision.refresh_from_db()
    assert decision.reverted_at and decision.product_id == product.pk and undo.decision == "undo"


@pytest.mark.django_db(transaction=True)
def test_database_flush_for_test_and_maintenance_tools_is_not_blocked(evidence):
    assert PageSnapshot.objects.exists() and PriceRecord.objects.exists()
    call_command("flush", interactive=False, verbosity=0)
    assert not PageSnapshot.objects.exists() and not PriceRecord.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["snapshot", "observation"])
def test_lower_level_save_base_and_base_manager_cannot_rewrite_evidence(evidence, kind):
    record = evidence[kind]
    field, value = ("raw_data", {"forged": True}) if kind == "snapshot" else ("price_toman", 1)
    setattr(record, field, value)
    with pytest.raises(ValidationError):
        record.save_base()
    with pytest.raises(ValidationError):
        record.save_base(raw=True)
    with pytest.raises(ValidationError):
        type(record)._base_manager.filter(pk=record.pk).update(**{field: value})
    with pytest.raises(ValidationError):
        type(record)._base_manager.filter(pk=record.pk).delete()
    assert type(record).objects.filter(pk=record.pk).exists()


@pytest.mark.django_db
def test_decision_history_cannot_be_repointed_or_edited(evidence):
    record = MatchDecision.objects.create(
        variant=evidence["variant"], method="human", decision="reject", evidence={"why": "original"}
    )
    record.evidence["why"] = "forged"
    with pytest.raises(ValidationError):
        record.save()
    with pytest.raises(ValidationError):
        MatchDecision._base_manager.filter(pk=record.pk).update(variant_id=999)
    record.refresh_from_db()
    assert record.evidence == {"why": "original"}
    from django.utils import timezone

    record.reverted_at = timezone.now()
    record.save(update_fields=["reverted_at"])
    record.reverted_at = None
    with pytest.raises(ValidationError):
        record.save(update_fields=["reverted_at"])


@pytest.mark.django_db
def test_deleting_actor_only_anonymizes_audit_attribution(evidence):
    user = get_user_model().objects.create_user(username="former-reviewer")
    record = MatchDecision.objects.create(
        variant=evidence["variant"], actor=user, method="human", decision="reject"
    )
    user.delete()
    record.refresh_from_db()
    assert record.actor_id is None and record.method == "human" and record.decision == "reject"


@pytest.mark.django_db
def test_training_run_metrics_are_append_only():
    run = ModelRun.objects.create(
        version="run-original", metrics={"precision": 0.5}, artifact_path="model.joblib"
    )
    run.metrics["precision"] = 1
    with pytest.raises(ValidationError):
        run.save_base()
    with pytest.raises(ValidationError):
        ModelRun._base_manager.filter(pk=run.pk).update(metrics={"precision": 1})
    run.refresh_from_db()
    assert run.metrics["precision"] == 0.5


@pytest.mark.django_db
@pytest.mark.parametrize(
    "model,protected", [(Category, "slug"), (ProductFamily, "key"), (RetailerProductPage, "source")]
)
def test_shared_identity_admin_cannot_change_slug_family_or_page_provenance(model, protected):
    user = get_user_model().objects.create_superuser(
        username="identity-reviewer", password="test-password"
    )
    request = RequestFactory().get("/admin/")
    request.user = user
    model_admin = admin.site._registry[model]
    assert protected in model_admin.get_readonly_fields(request)
    assert not model_admin.has_add_permission(request) and not model_admin.has_delete_permission(
        request
    )
