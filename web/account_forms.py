"""Public account creation retains Django's password and username validation."""

import re

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm

_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


class SmsPhoneForm(forms.Form):
    phone = forms.CharField(
        label="شمارهٔ موبایل",
        max_length=40,
        widget=forms.TextInput(
            attrs={"type": "tel", "autocomplete": "tel", "dir": "ltr", "placeholder": "09123456789"}
        ),
    )

    def clean_phone(self):
        digits = re.sub(r"[\s()\-]", "", self.cleaned_data["phone"].translate(_DIGITS))
        match = re.fullmatch(r"(?:0|(?:\+|00)?98)?(9[0-9]{9})", digits)
        if not match:
            raise forms.ValidationError("شمارهٔ موبایل ایران را وارد کنید.")
        return "+98" + match[1]


class SmsCodeForm(forms.Form):
    code = forms.CharField(
        label="کد پیامک‌شده",
        max_length=6,
        widget=forms.PasswordInput(
            attrs={"inputmode": "numeric", "autocomplete": "one-time-code", "dir": "ltr"}
        ),
    )

    def clean_code(self):
        code = self.cleaned_data["code"].translate(_DIGITS)
        if not re.fullmatch(r"[0-9]{6}", code):
            raise forms.ValidationError("کد شش‌رقمی پیامک را وارد کنید.")
        return code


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
