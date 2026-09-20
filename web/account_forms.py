"""Public account creation retains Django's password and username validation."""

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm


class UserRegistrationForm(UserCreationForm):
    email = forms.EmailField(
        label="ایمیل",
        required=False,
        max_length=254,
        widget=forms.EmailInput(attrs={"autocomplete": "email", "dir": "ltr"}),
        help_text="ایمیل در این مرحله تأیید نمی‌شود و برای ورود به حساب لازم نیست.",
    )

    class Meta(UserCreationForm.Meta):
        model = get_user_model()
        fields = ("username", "email")
        labels = {"username": "نام کاربری"}
        error_messages = {"username": {"unique": "این نام کاربری قبلاً ثبت شده است."}}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["username"].widget.attrs.update(autocomplete="username", dir="ltr")
        for name in ("password1", "password2"):
            self.fields[name].widget.attrs.update(autocomplete="new-password", dir="ltr")

    def save(self, commit=True):
        user = super().save(commit=False)
        # Public creation grants no staff role, even if callers provide extra
        # POST fields or mutate the unsaved instance before saving this form.
        user.is_staff = False
        user.is_superuser = False
        user.is_active = True
        if commit:
            user.save()
            self.save_m2m()
        return user
