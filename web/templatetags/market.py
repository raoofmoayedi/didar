from functools import lru_cache

from django import template
from django.conf import settings
from django.templatetags.static import static

from web.url_safety import display_image_url, source_product_url
from web.url_safety import safe_http_url as validate_http_url

register = template.Library()
register.filter("source_product_url", source_product_url)
register.filter("display_image_url", display_image_url)


def _read_catalog_css(font_url, extra):
    # These are trusted repository assets, never database or user content.
    try:
        root = settings.BASE_DIR / "static" / "css"
        names = ("site.css", "redesign.css", *extra)
        css = "\n".join((root / name).read_text(encoding="utf-8") for name in names)
    except OSError:
        return ""
    if "</style" in css.lower():
        return ""
    return css.replace("../fonts/Vazirmatn.woff2", font_url)


_cached_catalog_css = lru_cache(maxsize=8)(_read_catalog_css)


@register.simple_tag
def home_critical_css():
    """Remove cold-home stylesheet round trips; keep ordinary page caching."""
    read = _read_catalog_css if settings.DEBUG else _cached_catalog_css
    return read(static("fonts/Vazirmatn.woff2"), ("home.css",))


@register.simple_tag
def catalog_critical_css(route_name="search"):
    """Inline only known public page assets in exactly the original cascade order."""
    routes = {
        "category": (), "search": (), "store": (),
        "product": ("item-detail.css",), "offer": ("item-detail.css",),
        "compare": ("compare.css",),
        "login": ("accounts.css",), "signup": ("accounts.css",),
        "account": ("accounts.css",), "sms_login": ("accounts.css",),
        "sms_verify": ("accounts.css",), "password_change": ("accounts.css",),
        "password_change_done": ("accounts.css",),
    }
    if route_name not in routes:
        return ""
    read = _read_catalog_css if settings.DEBUG else _cached_catalog_css
    return read(static("fonts/Vazirmatn.woff2"), routes[route_name])


@register.filter
def safe_http_url(value):
    return validate_http_url(value)


@register.filter
def visual_image_url(product, thumbnail=False):
    return display_image_url(
        getattr(product, "display_image_url", getattr(product, "image_url", "")),
        thumbnail=bool(thumbnail),
    )


@register.filter
def offer_image_confirmed(offer):
    from catalog.services.color_display import image_color_confirmed

    return image_color_confirmed(offer)


TRANSLATION = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
LABELS = {
    "new": "نو",
    "used": "کارکرده",
    "refurbished": "بازسازی‌شده",
    "registered": "رجیسترشده",
    "unregistered": "رجیسترنشده",
    "not_applicable": "—",
    "in_stock": "موجود",
    "out_of_stock": "ناموجود",
    "discontinued": "توقف عرضه",
    "unknown": "نامشخص",
    "cash": "نقدی",
    "installment": "اقساطی",
    "new_report": "جدید",
    "resolved": "رسیدگی‌شده",
    "dismissed": "ردشده",
    "pending": "در انتظار",
    "deferred": "در انتظار شاهد",
    "insufficient_evidence": "شاهد کافی نیست",
    "reopen": "بازگشایی بررسی",
    "approved": "تأییدشده",
    "rejected": "ردشده",
    "superseded": "نسخهٔ جایگزین‌شده",
    "missing_identity": "مشخصات هویتی کافی نیست",
    "exact_identity_incomplete": "مشخصات دقیق نسخه ناقص یا متعارض است",
    "exact_source_evidence_missing": "شاهد معتبر برای هویت همین نسخه کافی نیست",
    "exact_peer_required": "نیاز به تأیید مستقل از فروشگاه دوم",
    "exact_canonical_reverification": "نیاز به بررسی مجدد محصول کاتالوگ",
    "exact_canonical_conflict": "تعارض با هویت یا اعضای محصول کاتالوگ",
    "exact_source_identity": "هویت دقیق با شاهد فروشگاه",
    "hard_conflict": "تعارض در مشخصات هویتی",
    "no_candidates": "نامزد خودکار پیدا نشده",
    "deterministic_review_required": "شواهد کافی برای تصمیم خودکار وجود ندارد",
    "replica_requires_review": "ادعای کالای کپی نیازمند بررسی",
    "decision_undone": "تصمیم قبلی بازگردانده شده",
    "wrong_price": "قیمت نادرست",
    "wrong_product": "تطبیق اشتباه",
    "unavailable": "ناموجودی",
    "other": "سایر",
    "ml": "مدل یادگیری ماشین",
    "human": "کاربر مسئول",
    "catalog": "ثبت کاتالوگ",
    "llm_identity_policy": "مدل زبانی و کنترل هویت",
    "match": "تطبیق",
    "create": "ساخت محصول",
    "reject": "رد تطبیق",
    "undo": "بازگردانی",
    "merge": "ادغام",
    "running": "در حال اجرا",
    "success": "موفق",
    "completed": "تکمیل‌شده",
    "failed": "ناموفق",
    "partial": "تکمیل ناقص",
    "synthetic": "دادهٔ مصنوعی",
}


@register.filter
def fa(value):
    return str(value).translate(TRANSLATION)


@register.filter
def money(value):
    if value is None or value == "":
        return "—"
    try:
        return format(int(value), ",").translate(TRANSLATION)
    except (ValueError, TypeError):
        return "—"


@register.filter
def display(value):
    return LABELS.get(str(value), value)


@register.filter
def spec_value(value):
    """Present technical values without altering the canonical data or JSON API."""
    if isinstance(value, bool):
        return "دارد" if value else "ندارد"
    if value is None or value == "":
        return "—"
    labels = {
        "registered": "رجیسترشده",
        "unregistered": "رجیسترنشده",
        "active": "فعال‌شده",
        "not_active": "فعال‌نشده",
        "replica": "کپی / غیراصل",
        "original": "اصل (طبق اعلام منبع)",
        "standard": "استاندارد",
        "full set": "مجموعهٔ کامل",
        "body": "فقط بدنه",
        "kit": "کیت همراه لنز",
        "wifi": "Wi-Fi",
        "cellular": "سیم‌کارت‌خور",
        "bluetooth": "بلوتوث",
        "wired": "سیمی",
        "wireless": "بی‌سیم",
        "digital": "دیجیتال",
        "disc": "دیسک‌خور",
        "aluminum": "آلومینیوم",
        "gps": "GPS",
        "5g": "5G",
        "4g": "4G",
        "wifi6": "Wi-Fi 6",
        "ips": "IPS",
        "qled": "QLED",
        "oled": "OLED",
        "mesh 1": "مش یک‌عددی",
        "mesh 3": "مش سه‌عددی",
    }
    if isinstance(value, (int, float)):
        return fa(value)
    return labels.get(str(value).lower(), value)


@register.simple_tag(takes_context=True)
def querystring(context, **changes):
    params = context["request"].GET.copy()
    for key, value in changes.items():
        if value is None:
            params.pop(key, None)
        else:
            params[key] = value
    return params.urlencode()
