"""Opt-in operator browser regressions using only a temporary, synthetic test DB."""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.db import connections
from django.urls import reverse

from catalog.models import (
    CatalogProduct,
    Category,
    MatchLabel,
    Offer,
    PageSnapshot,
    PriceRecord,
    RetailerProductPage,
    RetailerVariant,
    ReviewTask,
    Source,
    Store,
)
from catalog.profiles import identity_key

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(os.getenv("RUN_BROWSER_TESTS") != "1", reason="Opt-in browser suite"),
]


@pytest.fixture
def review_browser_catalog(transactional_db, settings):
    settings.CATALOG_DEMO_ENABLED = True
    category = Category.objects.create(slug="phone", name="موبایل")
    store = Store.objects.create(
        name="منبع ساختگی آزمون اپراتور", slug="review-browser-store", is_demo=True
    )
    source = Source.objects.create(
        store=store,
        key="review-browser-source",
        base_url="https://review.example.test",
        adapter="inline",
    )
    attrs = {"storage_gb": 128, "ram_gb": 8, "network": "5g", "package": "standard"}
    CatalogProduct.objects.bulk_create(
        [
            CatalogProduct(
                category=category,
                title=f"AAA Earlier synthetic phone {index:03}",
                brand="TEST",
                model=f"Other {index}",
                attributes=attrs,
                identity_key=f"review-browser-earlier-{index}",
                is_demo=True,
            )
            for index in range(110)
        ]
    )
    target = CatalogProduct.objects.create(
        category=category,
        title="ZZZ Tail target Alpha 5G 128GB",
        brand="TEST",
        model="Alpha 5G",
        attributes=attrs,
        identity_key=identity_key("phone", "TEST", "Alpha 5G", attrs),
        is_demo=True,
    )
    conflict_attrs = {**attrs, "storage_gb": 256}
    conflict = CatalogProduct.objects.create(
        category=category,
        title="ZZZ Conflict target Alpha 5G 256GB",
        brand="TEST",
        model="Alpha 5G",
        attributes=conflict_attrs,
        identity_key=identity_key("phone", "TEST", "Alpha 5G", conflict_attrs),
        is_demo=True,
    )

    def create_task(name, attributes):
        page = RetailerProductPage.objects.create(
            source=source,
            external_id=name,
            url=f"https://review.example.test/{name}",
            title=f"داده ساختگی آزمون {name}",
        )
        variant = RetailerVariant.objects.create(
            page=page,
            external_id=name,
            category=category,
            title=f"داده ساختگی آزمون {name} Alpha 5G 128GB",
            brand="TEST",
            model="Alpha 5G",
            attributes=attributes,
            identity_hash=identity_key("phone", "TEST", "Alpha 5G", attributes),
            status="review",
        )
        snapshot = PageSnapshot.objects.create(
            page=page,
            content_hash=f"review-browser-snapshot-{name}",
            parser_version="synthetic-test-only",
            raw_data={
                "category": "phone",
                "title": variant.title,
                "brand": variant.brand,
                "model": variant.model,
                "variants": [{"external_id": name, "attributes": attributes}],
                "evidence": {
                    "field_evidence": {
                        key: {
                            "status": "observed",
                            "value": value,
                            "observations": [
                                {
                                    "source": "synthetic test fixture",
                                    "label": key,
                                    "raw": str(value),
                                    "normalized": value,
                                }
                            ],
                        }
                        for key, value in attributes.items()
                    }
                },
            },
        )
        offer = Offer.objects.create(
            variant=variant,
            seller=store,
            price_toman=None,
            condition="unknown",
            price_kind="unknown",
            availability="unknown",
            registration="unknown",
        )
        PriceRecord.objects.create(
            offer=offer,
            snapshot=snapshot,
            price_toman=None,
            availability="unknown",
            event_key=f"review-browser-observation-{name}",
        )
        task = ReviewTask.objects.create(
            variant=variant,
            suggested_product=target,
            reason="missing_identity" if "package" not in attributes else "uncertain_match",
        )
        return task, variant, snapshot

    complete = create_task("complete", attrs)
    unknown = create_task(
        "unknown-package", {key: value for key, value in attrs.items() if key != "package"}
    )
    user = get_user_model().objects.create_user(
        "review-browser-operator", password="synthetic-browser-password", is_staff=True
    )
    return {
        "target": target,
        "conflict": conflict,
        "complete": complete,
        "unknown": unknown,
        "user": user,
    }


@pytest.fixture
def review_browser_page(review_browser_catalog):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1365, "height": 900}, locale="fa-IR")
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("dialog", lambda dialog: dialog.accept())
        yield page
        context.close()
        browser.close()
        assert errors == []


def expect():
    from playwright.sync_api import expect as playwright_expect

    return playwright_expect


def login(page, live_server, catalog):
    page.goto(live_server.url + reverse("login"))
    page.locator('[name="username"]').fill(catalog["user"].username)
    page.locator('[name="password"]').fill("synthetic-browser-password")
    page.locator('.login-page button[type="submit"]').click()
    expect()(page).to_have_url(live_server.url + reverse("operations"))


def select_search_result(page, query, product):
    page.locator("#review-search").fill(query)
    page.locator("#review-search").press("Enter")
    page.locator(f'a[href*="candidate={product.pk}"]').first.click()
    expect()(page.locator('#review-decision-form [name="product"]')).to_have_value(str(product.pk))


def fill_decision(page, reason, snapshot):
    page.locator("#review-decision-form #id_reason").fill(reason)
    page.locator("#review-decision-form #id_evidence_reference").fill(
        f"شاهد ساختگی آزمون: مشاهده ثبت‌شده #{snapshot.pk}، مشخصات منبع و محصول پایه."
    )


def screenshot(page, name):
    output = os.getenv("REVIEW_SCREENSHOT_DIR")
    if output:
        directory = Path(output)
        directory.mkdir(parents=True, exist_ok=True)
        page.evaluate("() => document.fonts.ready")
        page.screenshot(path=str(directory / f"{name}.png"), full_page=True)


def audit_state(task_id, variant_id):
    """Read the shared temporary DB outside Playwright's running event loop."""

    def read():
        try:
            variant = RetailerVariant.objects.get(pk=variant_id)
            return {
                "status": ReviewTask.objects.get(pk=task_id).status,
                "product_id": variant.product_id,
                "human_verified": variant.human_verified,
                "attributes": variant.attributes,
                "decisions": list(
                    variant.decisions.order_by("pk").values(
                        "pk", "decision", "reason", "actor_id", "evidence", "reverted_at"
                    )
                ),
                "labels": list(
                    MatchLabel.objects.filter(variant_id=variant_id).values(
                        "decision_id", "label", "is_active"
                    )
                ),
            }
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as worker:
        return worker.submit(read).result()


def test_operator_searches_late_candidate_approves_and_undoes_with_audit(
    review_browser_page, live_server, review_browser_catalog
):
    page, catalog = review_browser_page, review_browser_catalog
    task, variant, snapshot = catalog["complete"]
    login(page, live_server, catalog)
    page.locator(f'a[href="{reverse("review_detail", args=[task.pk])}"]').click()
    expect()(page.locator('#review-decision-form [name="product"]')).to_have_value("")
    expect()(page.locator('#review-decision-form button[value="approve"]')).to_be_disabled()
    select_search_result(page, "Tail target", catalog["target"])
    expect()(page.locator('#review-decision-form button[value="approve"]')).to_be_enabled()
    for label in ("برند", "مدل"):
        row = page.get_by_role("row").filter(
            has=page.get_by_role("rowheader", name=label, exact=True)
        )
        expect()(row).to_have_class("diff-equal")
    fill_decision(page, "مشخصات ثبت‌شده این داده ساختگی با محصول انتخابی برابر است.", snapshot)
    screenshot(page, "review-comparison-desktop")
    page.locator('#review-decision-form button[value="approve"]').click()
    expect()(page.locator(".notice.success")).to_be_visible()
    state = audit_state(task.pk, variant.pk)
    assert state["product_id"] == catalog["target"].pk and state["human_verified"]
    assert state["status"] == "resolved"
    decision = next(row for row in state["decisions"] if row["decision"] == "match")
    assert decision["actor_id"] == catalog["user"].pk
    assert decision["evidence"]["operator_review"]["source"]["snapshot_id"] == snapshot.pk
    assert state["labels"] == [{"decision_id": decision["pk"], "label": "same", "is_active": True}]

    page.locator(f'a[href="{reverse("decision_detail", args=[decision["pk"]])}"]').click()
    expect()(page.locator("#undo-decision-form")).to_be_visible()
    page.locator("#undo-decision-form #id_reason").fill(
        "بازگردانی تصمیم ساختگی برای آزمون حفظ تاریخچه."
    )
    page.locator('#undo-decision-form button[type="submit"]').click()
    expect()(page.locator(".notice.success")).to_be_visible()
    state = audit_state(task.pk, variant.pk)
    assert state["product_id"] is None and not state["human_verified"]
    assert state["status"] == "pending"
    assert state["decisions"][0]["reverted_at"] is not None
    assert state["decisions"][-1]["decision"] == "undo"
    assert state["decisions"][-1]["reason"].startswith("بازگردانی")
    assert not any(row["is_active"] for row in state["labels"])


def test_mobile_operator_defers_unknown_package_then_reopens_without_label(
    review_browser_page, live_server, review_browser_catalog
):
    page, catalog = review_browser_page, review_browser_catalog
    task, variant, snapshot = catalog["unknown"]
    page.set_viewport_size({"width": 390, "height": 844})
    login(page, live_server, catalog)
    page.locator(f'a[href="{reverse("review_detail", args=[task.pk])}"]').click()
    select_search_result(page, "Tail target", catalog["target"])
    expect()(page.locator('#review-decision-form button[value="approve"]')).to_be_disabled()
    expect()(page.locator('#review-decision-form button[value="create"]')).to_be_disabled()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
    fill_decision(page, "بسته در منبع ساختگی آزمون مشخص نشده است؛ شاهد کافی نیست.", snapshot)
    screenshot(page, "review-unknown-package-mobile")
    page.locator('#review-decision-form button[value="insufficient_evidence"]').click()
    expect()(page.locator('#review-decision-form button[value="reopen"]')).to_be_visible()
    state = audit_state(task.pk, variant.pk)
    assert state["status"] == "deferred"
    assert state["product_id"] is None and "package" not in state["attributes"]
    assert not state["labels"]
    fill_decision(page, "بازگشایی مورد ساختگی برای ادامه بررسی بدون تکمیل فرضی اطلاعات.", snapshot)
    page.locator('#review-decision-form button[value="reopen"]').click()
    expect()(
        page.locator('#review-decision-form button[value="insufficient_evidence"]')
    ).to_be_visible()
    state = audit_state(task.pk, variant.pk)
    assert state["status"] == "pending"
    assert state["product_id"] is None and "package" not in state["attributes"]
    assert not state["human_verified"]
    assert not state["labels"]
    assert [row["decision"] for row in state["decisions"]] == [
        "insufficient_evidence",
        "reopen",
    ]


def test_operator_cannot_approve_hard_conflicting_candidate(
    review_browser_page, live_server, review_browser_catalog
):
    page, catalog = review_browser_page, review_browser_catalog
    task, variant, _ = catalog["complete"]
    login(page, live_server, catalog)
    page.goto(live_server.url + reverse("review_detail", args=[task.pk]))
    select_search_result(page, "Conflict target", catalog["conflict"])
    expect()(page.locator('#review-decision-form button[value="approve"]')).to_be_disabled()
    state = audit_state(task.pk, variant.pk)
    assert not state["decisions"]
    assert not state["labels"]
