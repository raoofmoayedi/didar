import json
from unittest.mock import Mock

import pytest
from django.contrib.auth.models import AnonymousUser, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from catalog.models import Category, Offer, SiteSuggestion, Source, Store
from ingestion.site_suggestions import (
    approve_site_suggestion,
    normalize_site_url,
    reject_site_suggestion,
    submit_site_suggestion,
)
from ingestion.tasks import crawl_due_sources, crawl_source_task

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Suggestion submission/review must never resolve or contact a host")

    monkeypatch.setattr("socket.getaddrinfo", forbidden)
    monkeypatch.setattr("ingestion.http.SafeHTTPClient.get", forbidden)


@pytest.fixture
def category():
    return Category.objects.create(slug="phone", name="موبایل")


@pytest.fixture
def reviewer(django_user_model):
    user = django_user_model.objects.create_user("site-reviewer", is_staff=True)
    user.user_permissions.add(Permission.objects.get(codename="review_sitesuggestion"))
    return user


@pytest.fixture
def suggestion(category):
    return submit_site_suggestion(
        name="فروشگاه پیشنهادی", url="https://new-review-store.ir/phones", category=category
    )


def approve(suggestion, reviewer, selected_category, **overrides):
    options = {
        "entry_url": "https://new-review-store.ir/phones",
        "entry_kind": "catalog",
        "category": selected_category,
        "adapter": "phone-jsonld",
        "product_selector": "a.product",
        "next_selector": "a[rel=next]",
        "interval_minutes": 120,
    }
    options.update(overrides)
    return approve_site_suggestion(suggestion.pk, actor=reviewer, **options)


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost/",
        "http://shop.localhost/",
        "http://printer.local/",
        "http://shop.internal/",
        "http://home.arpa/",
        "https://example.com/",
        "http://127.0.0.1/",
        "http://10.1.2.3/",
        "http://192.168.1.1/",
        "http://169.254.169.254/",
        "http://0.0.0.0/",
        "http://100.64.0.1/",
        "http://224.0.0.1/",
        "http://[ff02::1]/",
        "http://[::1]/",
        "http://[fc00::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://2130706433/",
        "http://0177.0.0.1/",
        "http://0x7f000001/",
        "https://admin:secret@new-review-store.ir/",
        "https://@new-review-store.ir/",
        "https://new-review-store.ir:8443/",
        "https://new-review-store.ir:80/",
        "ftp://new-review-store.ir/",
        "//new-review-store.ir/",
        "new-review-store.ir",
        "https://new-review-store.ir\\@localhost/",
        "https://new-review-store.ir/\npath",
        "https://new-review-store.ir/with space",
        "https://bad_host.ir/",
        "https://a..ir/",
        "https://[invalid/",
    ],
)
def test_rejects_nonpublic_or_ambiguous_urls(url):
    with pytest.raises(ValidationError):
        submit_site_suggestion(name="فروشگاه", url=url)
    assert not SiteSuggestion.objects.exists()
    assert not Source.objects.exists()


def test_canonicalization_preserves_real_origin_but_deduplicates_www_and_scheme():
    url, origin, domain = normalize_site_url(
        "HTTPS://WWW.NEW-REVIEW-STORE.IR.:443/phones?q=one#top"
    )
    assert url == "https://www.new-review-store.ir/phones?q=one"
    assert origin == "https://www.new-review-store.ir"
    assert domain == "new-review-store.ir"
    submitted = submit_site_suggestion(name="فروشگاه", url=url)
    with pytest.raises(ValidationError) as error:
        submit_site_suggestion(name="نام دیگر", url="http://new-review-store.ir/other")
    assert error.value.code == "duplicate_suggestion"
    submitted.refresh_from_db()
    assert submitted.name == "فروشگاه"
    assert submitted.status == "pending"


def test_submit_is_pending_without_network_source_or_guessed_information(category):
    proposal = submit_site_suggestion(
        name=" فروشگاه ",
        url="https://new-review-store.ir/گوشی",
        notes=" توضیحات ",
        category=category,
        submitted_by=AnonymousUser(),
    )
    assert proposal.name == "فروشگاه"
    assert proposal.notes == "توضیحات"
    assert proposal.submitted_by is None
    assert proposal.submitted_via == "public"
    assert proposal.status == "pending"
    assert proposal.reviewed_at is None
    assert proposal.source is None
    assert proposal.category == category
    assert not Source.objects.exists()
    assert not Store.objects.exists()


def test_records_optional_submitter_and_provenance(reviewer):
    proposal = submit_site_suggestion(
        name="فروشگاه",
        url="https://new-review-store.ir/",
        submitted_by=reviewer,
        submitted_via="admin",
    )
    assert proposal.submitted_by == reviewer
    assert proposal.submitted_via == "admin"


@pytest.mark.parametrize(
    "changes",
    [
        {"name": ""},
        {"name": "x" * 151},
        {"notes": "x" * 2001},
        {"category": "phone"},
        {"submitted_via": "fake"},
    ],
)
def test_submission_field_validation(changes):
    arguments = {"name": "فروشگاه", "url": "https://new-review-store.ir/"} | changes
    with pytest.raises(ValidationError):
        submit_site_suggestion(**arguments)
    assert not SiteSuggestion.objects.exists()


@pytest.mark.parametrize(
    "active,demo,with_source",
    [
        (True, False, True),
        (False, False, True),
        (True, True, True),
        (True, False, False),
    ],
)
def test_existing_store_or_source_is_never_replaced(active, demo, with_source):
    store = Store.objects.create(
        name="قبلی",
        slug="existing",
        website="http://www.new-review-store.ir/",
        is_active=active,
        is_demo=demo,
    )
    if with_source:
        Source.objects.create(
            store=store,
            key="existing",
            base_url="https://new-review-store.ir",
            enabled=False,
            adapter="inline",
            config={"keep": True},
        )
    with pytest.raises(ValidationError) as error:
        submit_site_suggestion(name="جدید", url="https://new-review-store.ir/products")
    assert error.value.code == "configured_domain"
    store.refresh_from_db()
    assert store.name == "قبلی"
    assert store.is_active == active
    if with_source:
        assert Source.objects.get().config == {"keep": True}
        assert Source.objects.get().enabled is False


def test_approval_records_review_and_schedules_existing_worker_only(
    suggestion,
    category,
    reviewer,
    monkeypatch,
):
    dispatch = Mock()
    monkeypatch.setattr("ingestion.tasks.crawl_source_task.delay", dispatch)
    started = timezone.now()
    proposal = approve(suggestion, reviewer, category, review_note="بررسی ساختار فروشگاه")
    source = proposal.source
    dispatch.assert_not_called()
    assert proposal.status == "approved"
    assert proposal.reviewed_by == reviewer
    assert proposal.review_note == "بررسی ساختار فروشگاه"
    assert started <= source.next_crawl_at <= timezone.now()
    assert source.enabled and source.store.is_active and not source.store.is_demo
    assert not source.allow_private_hosts
    assert source.last_crawled_at is None
    assert source.interval_minutes == 120
    assert source.adapter == "phone-jsonld"
    assert source.config["defaults"] == {"category": "phone"}
    assert source.config["respect_robots"] is True
    assert source.config["timeout_seconds"] == 8
    assert source.config["retries"] == 0
    assert source.config["max_response_bytes"] == 2 * 1024 * 1024
    assert source.config["discovery"]["max_pages"] == 20
    assert source.config["discovery"]["max_products"] == 200
    assert source.config["discovery"]["bounded_refresh"] is True
    assert source.config["discovery"]["product_selector"] == "a.product"
    assert not source.runs.exists()
    result = crawl_due_sources()
    assert result["scheduled"] == [source.pk]
    assert dispatch.call_args.args == (source.pk,)
    assert dispatch.call_args.kwargs["lease_token"]


def test_unapproved_and_rejected_proposals_never_enter_schedule(suggestion, reviewer, monkeypatch):
    dispatch = Mock()
    monkeypatch.setattr("ingestion.tasks.crawl_source_task.delay", dispatch)
    assert crawl_due_sources()["scheduled"] == []
    reject_site_suggestion(suggestion.pk, actor=reviewer, reason="فروشگاه مناسب نیست")
    assert crawl_due_sources()["scheduled"] == []
    dispatch.assert_not_called()
    assert not Source.objects.exists()


@pytest.mark.parametrize(
    "kind,entry,changes",
    [
        ("product", "/product/one", {"currency": "IRR"}),
        ("sitemap", "/sitemap.xml", {"product_url_pattern": "/product/*", "currency": "IRT"}),
    ],
)
def test_product_and_sitemap_modes(suggestion, reviewer, category, kind, entry, changes):
    result = approve(
        suggestion,
        reviewer,
        category,
        entry_kind=kind,
        entry_url="https://new-review-store.ir" + entry,
        adapter="jsonld",
        **changes,
    )
    config = result.source.config
    assert config["defaults"]["currency"] == changes["currency"]
    assert config["respect_robots"] is True
    if kind == "product":
        assert config["urls"] == ["https://new-review-store.ir/product/one"]
        assert "discovery" not in config
    else:
        assert config["discovery"]["sitemaps"] == ["https://new-review-store.ir/sitemap.xml"]
        assert config["discovery"]["product_url_patterns"] == ["/product/*"]


@pytest.mark.parametrize(
    "changes",
    [
        {"entry_url": "https://another-review-store.ir/phones"},
        {"entry_url": "https://cdn.new-review-store.ir/phones"},
        {"entry_url": "https://127.0.0.1/phones"},
        {"entry_kind": "anything"},
        {"product_selector": ""},
        {"product_selector": "a["},
        {"next_selector": "a["},
        {"currency": "USD"},
        {"adapter": "inline"},
        {"interval_minutes": 0},
        {"interval_minutes": 10081},
        {"interval_minutes": True},
        {"max_pages": 101},
        {"max_products": 1001},
        {"max_products": -1},
        {"entry_kind": "sitemap", "product_url_pattern": ""},
        {"entry_kind": "sitemap", "product_url_pattern": "https://other.ir/*"},
        {"entry_kind": "sitemap", "product_url_pattern": "//other.ir/*"},
        {"review_note": "x" * 2001},
        {"category": None},
    ],
)
def test_invalid_review_never_leaves_partial_source(suggestion, reviewer, category, changes):
    with pytest.raises(ValidationError):
        approve(suggestion, reviewer, category, **changes)
    suggestion.refresh_from_db()
    assert suggestion.status == "pending"
    assert suggestion.reviewed_at is None
    assert not Store.objects.exists()
    assert not Source.objects.exists()


def test_phone_adapter_requires_phone_category(suggestion, reviewer):
    laptop = Category.objects.create(slug="laptop", name="لپ‌تاپ")
    with pytest.raises(ValidationError):
        approve(suggestion, reviewer, laptop)


@pytest.mark.parametrize(
    "entry_origin", ["http://new-review-store.ir", "https://www.new-review-store.ir"]
)
def test_reviewer_can_choose_same_domain_canonical_origin_preserving_submission(
    suggestion, reviewer, category, entry_origin
):
    result = approve(
        suggestion, reviewer, category, entry_kind="product", entry_url=entry_origin + "/product/one"
    )
    assert result.source.base_url == entry_origin
    assert result.source.store.website == entry_origin
    assert result.source.config["urls"] == [entry_origin + "/product/one"]
    assert result.origin == "https://new-review-store.ir"
    assert result.url == "https://new-review-store.ir/phones"
    assert result.domain_key == "new-review-store.ir"


@pytest.mark.parametrize("kind", ["anonymous", "ordinary", "staff", "inactive"])
def test_review_requires_active_staff_and_specific_permission(
    suggestion,
    category,
    django_user_model,
    kind,
):
    actor = (
        AnonymousUser()
        if kind == "anonymous"
        else django_user_model.objects.create_user(
            kind,
            is_staff=kind in {"staff", "inactive"},
            is_active=kind != "inactive",
        )
    )
    if kind in {"ordinary", "inactive"}:
        actor.user_permissions.add(Permission.objects.get(codename="review_sitesuggestion"))
    with pytest.raises(PermissionDenied):
        approve(suggestion, actor, category)
    with pytest.raises(PermissionDenied):
        reject_site_suggestion(suggestion.pk, actor=actor, reason="دلیل رد")
    assert not Source.objects.exists()


def test_superuser_can_approve(suggestion, category, django_user_model):
    admin = django_user_model.objects.create_superuser(
        "site-admin", "admin@review-store.ir", "unused"
    )
    assert approve(suggestion, admin, category).status == "approved"


def test_repeat_approval_is_idempotent_and_cannot_replace_live_source(
    suggestion, reviewer, category
):
    first = approve(suggestion, reviewer, category)
    first.source.enabled = False
    first.source.save(update_fields=["enabled"])
    second = approve(suggestion, reviewer, category, adapter="jsonld", currency="IRT")
    assert second.source_id == first.source_id
    assert second.reviewed_at == first.reviewed_at
    assert second.source.adapter == "phone-jsonld"
    assert second.source.enabled is False
    assert Source.objects.count() == Store.objects.count() == 1
    with pytest.raises(ValidationError):
        reject_site_suggestion(suggestion.pk, actor=reviewer, reason="رد دیرهنگام")


def test_rejection_preserves_original_review_and_blocks_resubmission(
    suggestion, reviewer, category
):
    with pytest.raises(ValidationError):
        reject_site_suggestion(suggestion.pk, actor=reviewer, reason=" ")
    rejected = reject_site_suggestion(
        suggestion.pk, actor=reviewer, reason="ساختار پشتیبانی نمی‌شود"
    )
    assert rejected.status == "rejected" and rejected.source is None
    duplicate = reject_site_suggestion(suggestion.pk, actor=reviewer, reason="دلیل متفاوت")
    assert duplicate.review_note == rejected.review_note
    assert duplicate.reviewed_at == rejected.reviewed_at
    with pytest.raises(ValidationError):
        approve(suggestion, reviewer, category)
    with pytest.raises(ValidationError) as error:
        submit_site_suggestion(name="نام دوم", url="http://www.new-review-store.ir/")
    assert error.value.code == "duplicate_suggestion"
    assert not Source.objects.exists()


def test_existing_source_added_after_submission_blocks_approval(suggestion, reviewer, category):
    store = Store.objects.create(name="قبلی", slug="old")
    source = Source.objects.create(
        store=store,
        key="old",
        base_url="http://www.new-review-store.ir",
        enabled=False,
        config={"preserve": True},
    )
    with pytest.raises(ValidationError) as error:
        approve(suggestion, reviewer, category)
    assert error.value.code == "configured_domain"
    assert Source.objects.count() == 1
    source.refresh_from_db()
    assert not source.enabled and source.config == {"preserve": True}


def test_transaction_rolls_back_store_when_source_creation_fails(
    suggestion,
    reviewer,
    category,
    monkeypatch,
):
    monkeypatch.setattr(Source.objects, "create", Mock(side_effect=RuntimeError("write failed")))
    with pytest.raises(RuntimeError, match="write failed"):
        approve(suggestion, reviewer, category)
    assert not Store.objects.exists()
    suggestion.refresh_from_db()
    assert suggestion.status == "pending"


def test_inconsistent_persisted_url_is_revalidated(suggestion, reviewer, category):
    SiteSuggestion.objects.filter(pk=suggestion.pk).update(origin="http://127.0.0.1")
    with pytest.raises(ValidationError):
        approve(suggestion, reviewer, category)
    assert not Source.objects.exists()


def test_database_requires_source_and_review_timestamp_for_approved(suggestion):
    with pytest.raises(IntegrityError), transaction.atomic():
        SiteSuggestion.objects.filter(pk=suggestion.pk).update(status="approved")
    suggestion.refresh_from_db()
    assert suggestion.status == "pending"


def test_approved_source_runs_existing_worker_and_persists_crawl_evidence(
    suggestion, reviewer, category, monkeypatch
):
    """The new workflow reaches the real parser/task with controlled HTTP bodies."""
    proposal = approve(
        suggestion,
        reviewer,
        category,
        entry_kind="product",
        adapter="jsonld",
        entry_url="https://new-review-store.ir/product/one",
    )
    product = {
        "@context": "https://schema.org",
        "@type": "Product",
        "sku": "one",
        "name": "Samsung Galaxy S24",
        "brand": {"name": "Samsung"},
        "model": "Galaxy S24",
        "additionalProperty": [{"@type": "PropertyValue", "name": "storage_gb", "value": 256}],
        "offers": {
            "@type": "Offer",
            "price": "50000000",
            "priceCurrency": "IRT",
            "availability": "https://schema.org/InStock",
        },
    }
    pages = {
        "https://new-review-store.ir/robots.txt": "User-agent: *\nAllow: /",
        "https://new-review-store.ir/product/one": (
            '<html><script type="application/ld+json">' + json.dumps(product) + "</script></html>"
        ),
    }
    fetched = []

    def fetch(client, url, *, content_types=None, url_guard=None):
        fetched.append(url)
        if url_guard:
            url_guard(url)
        client.last_url = url
        return pages[url]

    monkeypatch.setattr("ingestion.http.SafeHTTPClient.get", fetch)
    result = crawl_source_task(proposal.source_id)
    assert result["processed"] == 1
    assert result["failed"] == 0
    assert fetched == list(pages)
    run = proposal.source.runs.get()
    assert run.processed == 1 and run.finished_at is not None
    assert proposal.source.pages.count() == 1
    assert Offer.objects.get().price_toman == 50000000
    assert proposal.source.pages.get().snapshots.count() == 1
    proposal.source.refresh_from_db()
    assert proposal.source.last_crawled_at is not None
    assert proposal.source.next_crawl_at > timezone.now()
