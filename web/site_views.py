"""Public proposals never crawl; privileged approval only schedules a source."""

from functools import wraps

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Count, OuterRef, Q, Subquery
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from catalog.models import CrawlRun, SiteSuggestion
from ingestion.site_suggestions import (
    approve_site_suggestion,
    can_review_sites,
    reject_site_suggestion,
    submit_site_suggestion,
)
from web.site_forms import SiteApprovalForm, SiteQueueForm, SiteRejectionForm, SiteSuggestionForm
from web.views import staff_required


def site_admin_required(view):
    @staff_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not can_review_sites(request.user):
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapped


def _add_error(form, error):
    form.add_error(None, "؛ ".join(error.messages))


def _submit(request, *, administrative=False):
    form = SiteSuggestionForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        if form.cleaned_data["website"]:
            return redirect("site_suggestion_received")
        try:
            data = {key: form.cleaned_data[key] for key in ("name", "url", "category", "notes")}
            suggestion = submit_site_suggestion(
                **data,
                submitted_by=request.user if request.user.is_authenticated else None,
                submitted_via="admin" if administrative else "public",
            )
        except ValidationError as error:
            _add_error(form, error)
        else:
            if administrative:
                messages.success(
                    request, "سایت ثبت شد؛ برای شروع دریافت، محدودهٔ کرال را بررسی و تأیید کنید."
                )
                return redirect("site_suggestion_detail", pk=suggestion.pk)
            messages.success(request, "پیشنهاد شما دریافت شد و در صف بررسی مدیریت قرار گرفت.")
            return redirect("site_suggestion_received")
    return render(
        request,
        "web/site_suggest.html",
        {"form": form, "administrative": administrative},
        status=400 if request.method == "POST" else 200,
    )


@require_http_methods(["GET", "POST"])
def site_suggest(request):
    return _submit(request)


@require_GET
def site_suggestion_received(request):
    return render(request, "web/site_suggestion_received.html")


@require_http_methods(["GET", "POST"])
@site_admin_required
def admin_add_site(request):
    return _submit(request, administrative=True)


@require_GET
@site_admin_required
def site_suggestions(request):
    form = SiteQueueForm(request.GET)
    valid = form.is_valid()
    items = SiteSuggestion.objects.select_related("category", "source__store", "reviewed_by")
    if valid:
        if form.cleaned_data["status"] != "all":
            items = items.filter(status=form.cleaned_data["status"])
        if form.cleaned_data["q"]:
            items = items.filter(
                Q(name__icontains=form.cleaned_data["q"])
                | Q(domain_key__icontains=form.cleaned_data["q"])
            )
    else:
        items = items.none()
    latest = CrawlRun.objects.filter(source_id=OuterRef("source_id")).order_by("-started_at", "-pk")
    items = items.annotate(last_crawl_status=Subquery(latest.values("status")[:1]))
    counts = {
        row["status"]: row["count"]
        for row in SiteSuggestion.objects.values("status").annotate(count=Count("pk"))
    }
    return render(
        request,
        "web/site_suggestions.html",
        {
            "form": form,
            "page_obj": Paginator(items, 20).get_page(request.GET.get("page")),
            "pending_count": counts.get("pending", 0),
            "approved_count": counts.get("approved", 0),
            "rejected_count": counts.get("rejected", 0),
        },
        status=200 if valid else 400,
    )


def _suggestion(pk):
    return get_object_or_404(
        SiteSuggestion.objects.select_related(
            "category", "source__store", "submitted_by", "reviewed_by"
        ),
        pk=pk,
    )


def _detail(request, suggestion, *, approval_form=None, rejection_form=None, status=200):
    if approval_form is None:
        approval_form = SiteApprovalForm(
            initial={
                "entry_kind": "product",
                "entry_url": suggestion.url,
                "category": suggestion.category_id,
                "adapter": "jsonld",
                "interval_minutes": 360,
                "max_pages": 10,
                "max_products": 100,
            }
        )
    runs = (
        list(suggestion.source.runs.order_by("-started_at", "-pk")[:5])
        if suggestion.source_id
        else []
    )
    return render(
        request,
        "web/site_suggestion_detail.html",
        {
            "suggestion": suggestion,
            "approval_form": approval_form,
            "rejection_form": rejection_form or SiteRejectionForm(),
            "runs": runs,
            "latest_run": runs[0] if runs else None,
        },
        status=status,
    )


@require_GET
@site_admin_required
def site_suggestion_detail(request, pk):
    return _detail(request, _suggestion(pk))


@require_POST
@site_admin_required
def approve_site(request, pk):
    suggestion = _suggestion(pk)
    form = SiteApprovalForm(request.POST)
    if form.is_valid():
        try:
            approve_site_suggestion(pk, actor=request.user, **form.cleaned_data)
        except ValidationError as error:
            _add_error(form, error)
        else:
            messages.success(
                request,
                "سایت تأیید شد و در برنامهٔ دریافت قرار گرفت. نتیجهٔ اجرا در همین صفحه نمایش داده می‌شود.",
            )
            return redirect("site_suggestion_detail", pk=pk)
    suggestion.refresh_from_db()
    return _detail(request, suggestion, approval_form=form, status=400)


@require_POST
@site_admin_required
def reject_site(request, pk):
    suggestion = _suggestion(pk)
    form = SiteRejectionForm(request.POST)
    if form.is_valid():
        try:
            reject_site_suggestion(pk, actor=request.user, reason=form.cleaned_data["reason"])
        except ValidationError as error:
            _add_error(form, error)
        else:
            messages.success(request, "پیشنهاد با ثبت علت رد شد؛ منبعی برای کرال ساخته نشد.")
            return redirect("site_suggestion_detail", pk=pk)
    suggestion.refresh_from_db()
    return _detail(request, suggestion, rejection_form=form, status=400)
