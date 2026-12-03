from django import forms

from catalog.models import CatalogProduct, Category, Source, Store
from catalog.profiles import CLOTHING_ATTRIBUTES, LABELS, normalize_text
from catalog.services.numeric_ranges import RANGE_FIELDS
from catalog.services.search_registry import BOOLEAN_FIELDS, NUMERIC_SPEC_FIELDS, SPEC_FIELDS
from catalog.services.sort_intent import SORT_CHOICES
from catalog.services.visibility import catalog_categories, live_data, live_products

QUERY_FILTER_FIELDS = tuple(
    dict.fromkeys(
        (
            "category",
            "brand",
            "min_price",
            "max_price",
            "in_stock",
            "ram_gb",
            "storage_gb",
            "screen_inches",
            "connectivity",
            "edition",
            "color",
            "sort",
            *RANGE_FIELDS,
            *CLOTHING_ATTRIBUTES,
            *SPEC_FIELDS,
        )
    )
)


class SearchForm(forms.Form):
    q = forms.CharField(required=False, max_length=200, label="جست‌وجو")
    category = forms.ChoiceField(required=False, label="دسته‌بندی")
    brand = forms.CharField(required=False, max_length=100, label="برند")
    min_price = forms.IntegerField(
        required=False, min_value=0, max_value=2**63 - 1, label="از قیمت (تومان)"
    )
    max_price = forms.IntegerField(
        required=False, min_value=0, max_value=2**63 - 1, label="تا قیمت (تومان)"
    )
    in_stock = forms.BooleanField(required=False, label="فقط موجود")
    ram_gb = forms.IntegerField(required=False, min_value=1, max_value=2048, label="رم (گیگابایت)")
    storage_gb = forms.IntegerField(
        required=False, min_value=1, max_value=1000000, label="حافظه (گیگابایت)"
    )
    screen_inches = forms.FloatField(
        required=False, min_value=1, max_value=300, label="اندازهٔ نمایشگر (اینچ)"
    )
    connectivity = forms.CharField(
        required=False, max_length=50, label="نوع اتصال (wifi / cellular)"
    )
    edition = forms.CharField(required=False, max_length=100, label="نسخهٔ کنسول")
    garment_type = forms.CharField(required=False, max_length=80, label="نوع لباس")
    size = forms.CharField(required=False, max_length=60, label="سایز")
    color = forms.CharField(required=False, max_length=60, label="رنگ")
    material = forms.CharField(required=False, max_length=100, label="جنس پارچه")
    fit = forms.CharField(required=False, max_length=80, label="قواره")
    gender = forms.CharField(required=False, max_length=80, label="مناسب برای")
    style = forms.CharField(required=False, max_length=80, label="سبک")
    pattern = forms.CharField(required=False, max_length=80, label="طرح")
    query_overrides = forms.MultipleChoiceField(
        required=False,
        choices=[(name, name) for name in QUERY_FILTER_FIELDS],
        widget=forms.MultipleHiddenInput,
    )
    mode = forms.ChoiceField(
        required=False, choices=[("hybrid", "ترکیبی"), ("lexical", "کلاسیک"), ("vector", "برداری")]
    )
    sort = forms.ChoiceField(
        required=False,
        label="مرتب‌سازی",
        choices=SORT_CHOICES,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in SPEC_FIELDS:
            if field in self.fields:
                continue
            if field in BOOLEAN_FIELDS:
                self.fields[field] = forms.TypedChoiceField(
                    required=False,
                    label=LABELS[field],
                    choices=[("", "همه"), ("True", "دارد"), ("False", "ندارد")],
                    coerce=lambda value: value == "True",
                    empty_value=None,
                )
            elif field in NUMERIC_SPEC_FIELDS:
                self.fields[field] = forms.FloatField(
                    required=False, min_value=0, max_value=10_000_000, label=LABELS[field]
                )
            else:
                self.fields[field] = forms.CharField(
                    required=False, max_length=100, label=LABELS[field]
                )
        operator_labels = {"gt": "بیشتر از", "gte": "حداقل", "lt": "کمتر از", "lte": "حداکثر"}
        for name, (field, op) in RANGE_FIELDS.items():
            field_class = (
                forms.IntegerField
                if field in {"storage_gb", "ram_gb", "sim_count"}
                else forms.FloatField
            )
            maximum = {"storage_gb": 1_000_000, "ram_gb": 2048, "screen_inches": 300}.get(
                field, 10_000_000
            )
            self.fields[name] = field_class(
                required=False,
                min_value=1,
                max_value=maximum,
                label=f"{LABELS[field]} {operator_labels[op]}",
            )
        self.fields["category"].choices = [
            ("", "همه دسته‌ها"),
            *Category.objects.filter(catalog_categories()).values_list("slug", "name"),
        ]

    def clean(self):
        data = super().clean()
        if (
            data.get("min_price") is not None
            and data.get("max_price") is not None
            and data["min_price"] > data["max_price"]
        ):
            raise forms.ValidationError("حداقل قیمت نمی‌تواند بیشتر از حداکثر قیمت باشد.")
        data["mode"] = data.get("mode") or "hybrid"
        data["sort"] = data.get("sort") or "relevance"
        if data.get("screen_inches") is not None and data["screen_inches"].is_integer():
            data["screen_inches"] = int(data["screen_inches"])
        return data

    def clean_connectivity(self):
        return normalize_text(self.cleaned_data.get("connectivity", ""))

    def clean_edition(self):
        return normalize_text(self.cleaned_data.get("edition", ""))


class OfferFilterForm(forms.Form):
    color = forms.CharField(required=False, max_length=60, label="رنگ")
    condition = forms.ChoiceField(
        required=False, choices=[("new", "نو"), ("used", "کارکرده"), ("refurbished", "بازسازی‌شده")]
    )
    registration = forms.ChoiceField(
        required=False,
        choices=[
            ("", "پیش‌فرض قابل‌مقایسه"),
            ("any", "همهٔ وضعیت‌ها"),
            ("unknown", "اعلام‌نشده"),
            ("registered", "رجیسترشده"),
            ("unregistered", "رجیسترنشده"),
            ("not_applicable", "نامرتبط"),
        ],
    )

    def clean_condition(self):
        return self.cleaned_data.get("condition") or "new"


class ReportForm(forms.Form):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["product"].queryset = CatalogProduct.objects.filter(
            live_products(), is_active=True
        )
        self.fields["store"].queryset = Store.objects.filter(live_data(), is_active=True)

    product = forms.ModelChoiceField(
        queryset=CatalogProduct.objects.filter(is_active=True),
        required=False,
        widget=forms.HiddenInput,
    )
    store = forms.ModelChoiceField(
        queryset=Store.objects.filter(is_active=True), required=False, widget=forms.HiddenInput
    )
    kind = forms.ChoiceField(
        label="موضوع گزارش",
        choices=[
            ("wrong_price", "قیمت نادرست"),
            ("wrong_product", "تطبیق اشتباه محصول"),
            ("unavailable", "ناموجود بودن"),
            ("other", "سایر موارد"),
        ],
    )
    message = forms.CharField(
        label="توضیحات",
        min_length=5,
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 3, "placeholder": "مشکل را همراه با جزئیات بنویسید…"}),
    )

    def clean(self):
        data = super().clean()
        if not data.get("product") and not data.get("store"):
            raise forms.ValidationError("محصول یا فروشگاه مورد گزارش مشخص نیست.")
        return data


class ReviewQueueForm(forms.Form):
    q = forms.CharField(required=False, max_length=200, label="عنوان، مدل یا علت بررسی")
    status = forms.ChoiceField(
        required=False,
        label="وضعیت",
        choices=[
            ("pending", "در انتظار بررسی"),
            ("deferred", "در انتظار شاهد"),
            ("all", "هر دو وضعیت"),
        ],
    )
    category = forms.ModelChoiceField(queryset=Category.objects.all(), required=False, label="دسته")
    source = forms.ModelChoiceField(queryset=Source.objects.none(), required=False, label="منبع")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["source"].queryset = (
            Source.objects.filter(live_data("store__"), enabled=True, store__is_active=True)
            .select_related("store")
            .order_by("store__name", "key")
        )

    def clean_status(self):
        return self.cleaned_data.get("status") or "pending"


class ReviewSearchForm(forms.Form):
    q = forms.CharField(required=False, max_length=200, label="جست‌وجوی همهٔ محصولات این دسته")
    candidate = forms.IntegerField(required=False, min_value=1, max_value=9223372036854775807)


class ReviewDecisionForm(forms.Form):
    action = forms.ChoiceField(
        choices=[
            (value, value)
            for value in ("approve", "reject", "create", "insufficient_evidence", "reopen")
        ],
        widget=forms.HiddenInput,
    )
    token = forms.CharField(max_length=128, widget=forms.HiddenInput)
    candidate_token = forms.CharField(required=False, max_length=128, widget=forms.HiddenInput)
    product = forms.IntegerField(
        required=False, min_value=1, max_value=9223372036854775807, widget=forms.HiddenInput
    )
    reason = forms.CharField(
        label="دلیل تصمیم", min_length=5, max_length=2000, widget=forms.Textarea(attrs={"rows": 3})
    )
    evidence_reference = forms.CharField(
        label="ارجاع به شاهد یا توضیح محل بررسی",
        min_length=5,
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 2}),
    )

    def clean(self):
        data = super().clean()
        if data.get("action") in {"approve", "reject"} and not data.get("product"):
            self.add_error("product", "برای تأیید یا رد، یک محصول پایه را صریحاً انتخاب کنید.")
        return data


class UndoDecisionForm(forms.Form):
    token = forms.CharField(max_length=128, widget=forms.HiddenInput)
    reason = forms.CharField(
        label="دلیل بازگردانی",
        min_length=5,
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 2}),
    )
