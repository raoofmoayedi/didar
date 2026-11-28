"""Staff review pages: explicit candidate choice, evidence, and auditable actions."""

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_POST

from catalog.models import MatchDecision, ReviewTask
from catalog.profiles import LABELS
from catalog.services.visibility import live_data
from matching.label_mapping_approval import approve_identity_label_mapping
from matching.review import (
    decision_token,
    product_token,
    review_token,
    submit_review,
    undo_operator_decision,
)
from web.forms import ReviewDecisionForm, ReviewSearchForm, UndoDecisionForm
from web.review_candidates import (
    candidate_page,
    candidate_products,
    candidate_row,
    ranked_candidates,
)
from web.review_evidence import build_review_evidence
from web.views import staff_required


def review_tasks():
    return ReviewTask.objects.filter(live_data("variant__page__source__store__")).select_related(
        "variant__category", "variant__page__source__store", "variant__product", "suggested_product"
    )


def decision_rows(variant):
    decisions = variant.decisions.select_related("actor", "product").order_by("-pk")
    latest = decisions.values_list("pk", flat=True).first()
    return decisions, latest


def decorate_decision(decision, latest_id):
    decision.can_undo = (
        decision.pk == latest_id
        and not decision.reverted_at
        and decision.decision != "undo"
        and decision.variant.is_current
    )
    decision.undo_token = decision_token(decision) if decision.can_undo else ""
    decision.reference = decision.evidence.get("operator_review", {}).get("evidence_reference", "")
    return decision


def review_context(request, task, *, decision_form=None):
    search_form = ReviewSearchForm(request.GET)
    valid_search = search_form.is_valid()
    search = search_form.cleaned_data if valid_search else {}
    selected_id = search.get("candidate")
    if decision_form is not None and decision_form.is_bound:
        # Invalid candidate identifiers must not reach the database lookup.
        selected_id = decision_form.cleaned_data.get("product")
    selected = None
    if selected_id:
        selected = get_object_or_404(candidate_products(task.variant), pk=selected_id)
    evidence = build_review_evidence(
        task.variant, candidates=[selected] if selected else [], task=task
    )
    candidates = candidate_page(task.variant, search.get("q", ""), request.GET.get("page"))
    recommendations = ranked_candidates(task.variant) if not search.get("q") else []
    if decision_form is None:
        snapshot = evidence.get("snapshot")
        reference = (
            f"مشاهدهٔ ثبت‌شده #{snapshot['id']}، نسخهٔ {task.variant.revision}" if snapshot else ""
        )
        decision_form = ReviewDecisionForm(
            initial={
                "token": review_token(task, source_evidence=evidence["token_source"]),
                "product": selected.pk if selected else None,
                "candidate_token": product_token(selected) if selected else "",
                "evidence_reference": reference,
            }
        )
    decisions, latest = decision_rows(task.variant)
    history = Paginator(decisions, 10).get_page(request.GET.get("history_page"))
    for decision in history:
        decision.variant = task.variant
        decorate_decision(decision, latest)
    can_review = (
        task.variant.is_current
        and task.status in {"pending", "deferred"}
        and task.variant.page.source.enabled
        and task.variant.page.source.store.is_active
    )
    proposed = task.evidence.get("label_mapping_candidates") or task.evidence.get(
        "llm_label_mappings", {}
    )
    label_mappings = (
        [
            {**mapping, "field_label": LABELS.get(mapping.get("field"), mapping.get("field"))}
            for mapping in proposed.get("mappings", [])
            if isinstance(mapping, dict)
        ]
        if isinstance(proposed, dict) and isinstance(proposed.get("mappings"), list)
        else []
    )
    recovered = task.evidence.get("deterministic_recovery", {})
    recovered = recovered.get("claims", []) if isinstance(recovered, dict) else []
    recovered = recovered if isinstance(recovered, list) else []
    return {
        "task": task,
        "evidence": evidence,
        "search_form": search_form,
        "candidate_page": candidates,
        "recommendations": recommendations,
        "selected": selected,
        "selected_row": candidate_row(task.variant, selected) if selected else None,
        "decision_form": decision_form,
        "history_page": history,
        "can_review": can_review,
        "label_mappings": label_mappings,
        "recovered_facts": [
            {**claim, "field_label": LABELS.get(claim.get("field"), claim.get("field"))}
            for claim in recovered
            if isinstance(claim, dict)
        ],
        "can_approve_label_mapping": can_review
        and task.status == "pending"
        and request.user.has_perm("catalog.change_source"),
        "search_valid": valid_search,
    }


@require_GET
@staff_required
def review_detail(request, pk):
    task = get_object_or_404(review_tasks(), pk=pk)
    context = review_context(request, task)
    return render(
        request, "web/review_detail.html", context, status=200 if context["search_valid"] else 400
    )


@require_POST
@staff_required
def review_action(request, pk):
    task = get_object_or_404(review_tasks(), pk=pk)
    form = ReviewDecisionForm(request.POST)
    if form.is_valid():
        data = form.cleaned_data
        try:
            submit_review(
                task.pk,
                action=data["action"],
                actor=request.user,
                reason=data["reason"],
                evidence_reference=data["evidence_reference"],
                token=data["token"],
                product_id=data.get("product"),
                candidate_token=data.get("candidate_token"),
            )
        except (ValidationError, ValueError) as error:
            form.add_error(
                None, "ثبت تصمیم انجام نشد: " + "; ".join(getattr(error, "messages", [str(error)]))
            )
        else:
            messages.success(request, "تصمیم و ارجاع به شاهد ثبت شد؛ تاریخچه محفوظ است.")
            return redirect("review_detail", pk=task.pk)
    else:
        form.add_error(None, "ثبت تصمیم انجام نشد؛ فیلدهای مشخص‌شده را بررسی کنید.")
    task.refresh_from_db()
    return render(
        request,
        "web/review_detail.html",
        review_context(request, task, decision_form=form),
        status=400,
    )


@require_POST
@staff_required
def review_label_mapping(request, pk):
    task = get_object_or_404(review_tasks(), pk=pk)
    try:
        created = approve_identity_label_mapping(
            task.pk,
            request.POST.get("label", ""),
            request.POST.get("field", ""),
            actor=request.user,
        )
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
    else:
        messages.success(
            request, "نگاشت برای کرال بعدی ثبت شد." if created else "این نگاشت قبلاً ثبت شده است."
        )
    return redirect("review_detail", pk=task.pk)


def decision_context(decision, *, undo_form=None):
    latest = decision.variant.decisions.order_by("-pk").values_list("pk", flat=True).first()
    decorate_decision(decision, latest)
    return {
        "decision": decision,
        "review_task": review_tasks().filter(variant=decision.variant).order_by("-pk").first(),
        "undo_form": undo_form or UndoDecisionForm(initial={"token": decision.undo_token}),
    }


def visible_decisions():
    return MatchDecision.objects.filter(live_data("variant__page__source__store__")).select_related(
        "variant__page__source__store", "variant__category", "actor", "product"
    )


@require_GET
@staff_required
def decision_detail(request, pk):
    decision = get_object_or_404(visible_decisions(), pk=pk)
    return render(request, "web/decision_detail.html", decision_context(decision))


@require_POST
@staff_required
def undo_match(request, pk):
    decision = get_object_or_404(visible_decisions(), pk=pk)
    form = UndoDecisionForm(request.POST)
    if form.is_valid():
        try:
            undo_operator_decision(decision.pk, actor=request.user, **form.cleaned_data)
        except (ValidationError, ValueError) as error:
            form.add_error(None, "; ".join(getattr(error, "messages", [str(error)])))
        else:
            messages.success(request, "تصمیم بازگردانده شد؛ دلیل و سوابق آن حفظ شده است.")
            task = review_tasks().filter(variant=decision.variant).order_by("-pk").first()
            return redirect("review_detail", pk=task.pk) if task else redirect("operations")
    decision.refresh_from_db()
    return render(
        request, "web/decision_detail.html", decision_context(decision, undo_form=form), status=400
    )
