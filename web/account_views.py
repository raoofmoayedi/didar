"""Ordinary accounts and operator accounts share Django's authenticated session."""

from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.views import LoginView
from django.db import IntegrityError, transaction
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods

from catalog.models import SiteSuggestion
from web.account_forms import SmsCodeForm, SmsPhoneForm, UserRegistrationForm
from web.sms import SmsDeliveryError, sms_login_available
from web.sms_login import SmsRateLimited, issue_login_code, verify_login_code

_SMS_SESSION = "sms_login_challenge"


class AccountLoginView(LoginView):
    template_name = "registration/login.html"
    authentication_form = AuthenticationForm
    redirect_authenticated_user = False

    def get_default_redirect_url(self):
        return reverse("operations" if self.request.user.is_staff else "account")

    def get_context_data(self, **kwargs):
        return {
            **super().get_context_data(**kwargs),
            "sms_login_available": sms_login_available(self.request),
        }


@never_cache
@sensitive_post_parameters("password1", "password2")
@csrf_protect
@require_http_methods(["GET", "POST"])
def signup(request):
    if request.user.is_authenticated:
        return redirect("account")
    form = UserRegistrationForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                user = form.save()
        except IntegrityError:
            # The database's username uniqueness still protects simultaneous
            # registrations after the form's initial availability check.
            form.add_error("username", "این نام کاربری قبلاً ثبت شده است.")
        else:
            login(request, user, backend="django.contrib.auth.backends.ModelBackend")
            return redirect("account")
    return render(
        request,
        "registration/signup.html",
        {"form": form, "sms_login_available": sms_login_available(request)},
        status=400 if request.method == "POST" else 200,
    )


def _safe_next(request, destination):
    if url_has_allowed_host_and_scheme(
        destination, allowed_hosts={request.get_host()}, require_https=True
    ):
        return destination
    return ""


@never_cache
@sensitive_post_parameters("phone")
@csrf_protect
@require_http_methods(["GET", "POST"])
def sms_login(request):
    if not sms_login_available(request):
        raise Http404
    if request.user.is_authenticated:
        return redirect("account")
    pending = request.session.get(_SMS_SESSION, {})
    next_url = _safe_next(
        request,
        request.POST.get("next")
        if request.method == "POST"
        else request.GET.get("next", pending.get("next")),
    )
    form = SmsPhoneForm(
        request.POST if request.method == "POST" else None,
        initial={"phone": pending.get("phone")},
    )
    status = 200
    if request.method == "POST":
        status = 400
        if form.is_valid():
            phone = form.cleaned_data["phone"]
            try:
                nonce = issue_login_code(phone, request.META.get("REMOTE_ADDR", ""))
            except SmsRateLimited:
                form.add_error(None, "تعداد درخواست‌ها زیاد است. کمی بعد دوباره تلاش کنید.")
                status = 429
            except SmsDeliveryError:
                form.add_error(None, "ارسال پیامک انجام نشد. کمی بعد دوباره تلاش کنید.")
                status = 503
            else:
                request.session[_SMS_SESSION] = {"phone": phone, "nonce": nonce, "next": next_url}
                return redirect("sms_verify")
    return render(
        request, "registration/sms_login.html", {"form": form, "next": next_url}, status=status
    )


@never_cache
@sensitive_post_parameters("code")
@csrf_protect
@require_http_methods(["GET", "POST"])
def sms_verify(request):
    if not sms_login_available(request):
        raise Http404
    if request.user.is_authenticated:
        return redirect("account")
    pending = request.session.get(_SMS_SESSION)
    if not pending:
        return redirect("sms_login")
    form = SmsCodeForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        user = verify_login_code(pending["phone"], pending["nonce"], form.cleaned_data["code"])
        if user is not None:
            request.session.pop(_SMS_SESSION, None)
            login(request, user, backend="web.auth_backends.SmsSessionBackend")
            return redirect(_safe_next(request, pending["next"]) or reverse("account"))
        form.add_error("code", "کد معتبر نیست یا منقضی شده. در صورت نیاز کد تازه بگیرید.")
    return render(
        request,
        "registration/sms_login.html",
        {"form": form, "verifying": True, "phone_suffix": pending["phone"][-4:]},
        status=400 if request.method == "POST" else 200,
    )


@never_cache
@login_required
@require_GET
def account(request):
    own_suggestions = SiteSuggestion.objects.filter(submitted_by=request.user)
    labels = dict(SiteSuggestion.Status.choices)
    suggestions = [
        {**item, "status_label": labels[item["status"]]}
        for item in own_suggestions.values("id", "name", "domain_key", "status", "submitted_at")[
            :20
        ]
    ]
    return render(
        request,
        "registration/account.html",
        {"suggestions": suggestions, "suggestion_count": own_suggestions.count()},
    )
