"""Bounded public proposals and explicit administrator crawl configuration."""

from django import forms

from catalog.models import Category, SiteSuggestion
from catalog.profiles import PROFILES
from catalog.services.visibility import catalog_categories
from ingestion.site_suggestions import normalize_site_url


def categories():
    return Category.objects.filter(catalog_categories(), slug__in=PROFILES).order_by(
        "order", "name"
    )


class SiteSuggestionForm(forms.Form):
    name = forms.CharField(label="نام فروشگاه", min_length=2, max_length=150)
    url = forms.URLField(
        label="نشانی سایت یا صفحهٔ محصول",
        max_length=1000,
        assume_scheme="https",
        widget=forms.URLInput(
            attrs={"dir": "ltr", "placeholder": "https://shop.example/product/…"}
        ),
        help_text="نشانی عمومی فروشگاه را وارد کنید. بهتر است لینک یک محصول یا دسته را بفرستید.",
    )
    category = forms.ModelChoiceField(
        queryset=Category.objects.none(),
        label="دستهٔ محصولات",
        required=False,
        empty_label="مطمئن نیستم / انتخاب نشده",
    )
    notes = forms.CharField(
        label="توضیحات (اختیاری)",
        required=False,
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 4}),
        help_text="چه محصولاتی در این فروشگاه عرضه می‌شود؟ اطلاعات شخصی یا رمز عبور ننویسید.",
    )
    website = forms.CharField(required=False, max_length=200, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].queryset = categories()

    def clean_url(self):
        return normalize_site_url(self.cleaned_data["url"])[0]


class SiteApprovalForm(forms.Form):
    entry_kind = forms.ChoiceField(
        label="از کجا دریافت شود؟",
        choices=[
            ("product", "یک صفحهٔ محصول"),
            ("catalog", "صفحهٔ فهرست محصولات"),
            ("sitemap", "نقشهٔ سایت (sitemap)"),
        ],
    )
    entry_url = forms.URLField(
        label="نشانی شروع دریافت",
        max_length=1000,
        assume_scheme="https",
        widget=forms.URLInput(attrs={"dir": "ltr"}),
        help_text="نشانی نهایی روی همین دامنه را پس از بررسی وارد کنید؛ اصلاح http/https یا www مجاز است، تغییر به سایت دیگر مجاز نیست.",
    )
    category = forms.ModelChoiceField(queryset=Category.objects.none(), label="دستهٔ این محدوده")
    adapter = forms.ChoiceField(
        label="روش استخراج",
        choices=[
            ("jsonld", "اطلاعات ساختاریافتهٔ محصول"),
            ("phone-jsonld", "اطلاعات ساختاریافتهٔ گوشی با بررسی عنوان"),
        ],
        help_text="اگر سایت اطلاعات ساختاریافتهٔ قابل استفاده ندارد، به استخراج‌گر اختصاصی نیاز دارد.",
    )
    interval_minutes = forms.IntegerField(
        label="فاصلهٔ دریافت دوباره (دقیقه)",
        min_value=15,
        max_value=10080,
    )
    currency = forms.ChoiceField(
        label="واحد پول، فقط در صورت اطمینان",
        required=False,
        choices=[
            ("", "اعلام نشده؛ فقط از دادهٔ سایت خوانده شود"),
            ("IRR", "ریال"),
            ("IRT", "تومان"),
        ],
        help_text="واحد نامعلوم حدس زده نمی‌شود. انتخاب این مقدار باید بر اساس اطلاعات همان فروشگاه باشد.",
    )
    product_selector = forms.CharField(
        label="انتخابگر لینک محصول (CSS)",
        required=False,
        max_length=500,
        widget=forms.TextInput(attrs={"dir": "ltr", "placeholder": "a.product-link"}),
        help_text="برای فهرست محصولات الزامی است؛ باید با ساختار واقعی آن صفحه مطابقت داشته باشد.",
    )
    next_selector = forms.CharField(
        label="انتخابگر صفحهٔ بعد (اختیاری)",
        required=False,
        max_length=500,
        widget=forms.TextInput(attrs={"dir": "ltr", "placeholder": "a[rel=next]"}),
    )
    product_url_pattern = forms.CharField(
        label="الگوی مسیر محصول",
        required=False,
        max_length=500,
        widget=forms.TextInput(attrs={"dir": "ltr", "placeholder": "/product/*"}),
        help_text="برای نقشهٔ سایت الزامی است؛ مسیرهای خارج از این الگو دریافت نمی‌شوند.",
    )
    max_pages = forms.IntegerField(label="سقف صفحات کشف در هر اجرا", min_value=1, max_value=100)
    max_products = forms.IntegerField(label="سقف محصولات در هر اجرا", min_value=1, max_value=1000)
    review_note = forms.CharField(
        label="یادداشت بررسی (اختیاری)",
        required=False,
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].queryset = categories()


class SiteRejectionForm(forms.Form):
    reason = forms.CharField(
        label="علت رد پیشنهاد",
        min_length=5,
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 3}),
    )


class SiteQueueForm(forms.Form):
    status = forms.ChoiceField(
        label="وضعیت",
        required=False,
        choices=[
            ("pending", "در انتظار بررسی"),
            ("approved", "تأییدشده"),
            ("rejected", "ردشده"),
            ("all", "همه"),
        ],
    )
    q = forms.CharField(label="جست‌وجوی نام یا دامنه", required=False, max_length=200)

    def clean_status(self):
        return self.cleaned_data.get("status") or SiteSuggestion.Status.PENDING
