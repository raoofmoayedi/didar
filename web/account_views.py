"""Ordinary accounts and operator accounts share Django's authenticated session."""

from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.views import LoginView
from django.db import IntegrityError, transaction
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods

from catalog.models import SiteSuggestion
from web.account_forms import UserRegistrationForm


class AccountLoginView(LoginView):
    template_name = "registration/login.html"
    authentication_form = AuthenticationForm
    redirect_authenticated_user = False

    def get_default_redirect_url(self):
        return reverse("operations" if self.request.user.is_staff else "account")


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
            login(request, user)
            return redirect("account")
    return render(
        request,
        "registration/signup.html",
        {"form": form},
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
