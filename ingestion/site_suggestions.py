"""Store proposals and explicit approval; neither operation makes network requests.

Public input never creates a Source. An authorized review creates a bounded,
robots-aware source that the existing scheduler can pick up after commit. DNS
and redirect validation remain the responsibility of the pinned HTTP client at
crawl time: a syntactically public hostname is not proof of a public address.
"""

import ipaddress
import re
from urllib.parse import quote, urlsplit, urlunsplit

import soupsieve
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from catalog.models import Category, SiteSuggestion, Source, Store
from catalog.profiles import PROFILES
from catalog.services.visibility import catalog_categories

REVIEW_PERMISSION = "catalog.review_sitesuggestion"
_LOCAL_SUFFIXES = (
    "localhost",
    "local",
    "internal",
    "invalid",
    "test",
    "example",
    "home",
    "lan",
    "home.arpa",
    "example.com",
    "example.net",
    "example.org",
)


def normalize_site_url(value):
    """Return (URL, actual origin, deduplication domain) without resolving DNS."""
    error = "آدرس کامل یک سایت عمومی با http یا https را وارد کنید."
    if not isinstance(value, str):
        raise ValidationError(error)
    value = value.strip()
    if (
        not value
        or len(value) > 1000
        or "\\" in value
        or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ValidationError(error)
    try:
        parts = urlsplit(value)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.port not in {None, 80 if parts.scheme == "http" else 443}
        ):
            raise ValueError
        hostname = parts.hostname.rstrip(".").encode("idna").decode("ascii").lower()
    except (UnicodeError, ValueError):
        raise ValidationError(error) from None
    if "%" in hostname or any(
        hostname == suffix or hostname.endswith("." + suffix) for suffix in _LOCAL_SUFFIXES
    ):
        raise ValidationError("آدرس‌های محلی، خصوصی و رزروشده پذیرفته نمی‌شوند.")
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        labels = hostname.split(".")
        if (
            len(labels) < 2
            or len(hostname) > 253
            or not re.fullmatch(r"[a-z][a-z0-9-]*", labels[-1])
            or any(
                not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels
            )
        ):
            raise ValidationError(error) from None
        authority = hostname
    else:
        if not address.is_global or address.is_multicast or address.is_reserved:
            raise ValidationError("آدرس‌های محلی، خصوصی و رزروشده پذیرفته نمی‌شوند.")
        hostname = address.compressed
        authority = f"[{hostname}]" if address.version == 6 else hostname
    origin = f"{parts.scheme}://{authority}"
    normalized = urlunsplit(
        (
            parts.scheme,
            authority,
            quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~"),
            quote(parts.query, safe="/%?:@!$&'()*+,;=-._~"),
            "",
        )
    )
    if len(origin) > 200 or len(normalized) > 1000:
        raise ValidationError("آدرس سایت بیش از حد طولانی است.")
    domain = hostname.removeprefix("www.")
    return normalized, origin, domain


def _text(value, maximum, *, required=False, label="متن"):
    if not isinstance(value, str):
        raise ValidationError(f"{label} معتبر نیست.")
    value = value.strip()
    if (required and not value) or len(value) > maximum:
        raise ValidationError(f"{label} باید بین {1 if required else 0} و {maximum} نویسه باشد.")
    return value


def _category(value, *, required=False):
    if value is None and not required:
        return None
    if (
        not isinstance(value, Category)
        or not value.pk
        or value.slug not in PROFILES
        or not Category.objects.filter(catalog_categories(), pk=value.pk, slug=value.slug).exists()
    ):
        raise ValidationError("یک دسته‌بندی پشتیبانی‌شده انتخاب کنید.")
    return value


def _existing_domain(domain):
    # Older sources may have nonpublic/local fixture addresses. Their metadata
    # can still be compared without either DNS or changing their configuration.
    for model, field in ((Source, "base_url"), (Store, "website")):
        for value in model.objects.exclude(**{field: ""}).values_list(field, flat=True):
            try:
                host = urlsplit(value).hostname or ""
                key = host.rstrip(".").encode("idna").decode("ascii").lower()
            except (ValueError, UnicodeError):
                continue
            if key.removeprefix("www.") == domain:
                return True
    return False


def _check_new_domain(domain):
    if _existing_domain(domain):
        raise ValidationError(
            "این دامنه قبلاً در فروشگاه‌ها یا منابع ثبت شده است؛ تنظیمات همان منبع را بررسی کنید.",
            code="configured_domain",
        )


def submit_site_suggestion(
    *, name, url, category=None, notes="", submitted_by=None, submitted_via="public"
):
    normalized, origin, domain = normalize_site_url(url)
    if SiteSuggestion.objects.filter(domain_key=domain).exists():
        raise ValidationError(
            "این سایت قبلاً پیشنهاد شده است و پیشنهاد تکراری ثبت نمی‌شود.",
            code="duplicate_suggestion",
        )
    _check_new_domain(domain)
    if submitted_by is not None and not submitted_by.is_authenticated:
        submitted_by = None
    suggestion = SiteSuggestion(
        name=_text(name, 150, required=True, label="نام فروشگاه"),
        url=normalized,
        origin=origin,
        domain_key=domain,
        category=_category(category),
        notes=_text(notes, 2000, label="توضیحات"),
        submitted_by=submitted_by,
        submitted_via=submitted_via,
    )
    try:
        with transaction.atomic():
            suggestion.full_clean()
            suggestion.save()
    except IntegrityError:
        # The unique domain constraint also covers simultaneous submissions.
        raise ValidationError(
            "این سایت قبلاً پیشنهاد شده است و پیشنهاد تکراری ثبت نمی‌شود.",
            code="duplicate_suggestion",
        ) from None
    return suggestion


def can_review_sites(user):
    return bool(
        user.is_authenticated
        and user.is_active
        and user.is_staff
        and user.has_perm(REVIEW_PERMISSION)
    )


def _require_reviewer(actor):
    if actor is None or not can_review_sites(actor):
        raise PermissionDenied


def _integer(value, low, high, label):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValidationError(f"{label} باید عددی بین {low} و {high} باشد.")
    return value


def _selector(value, *, required=False):
    value = _text(value, 500, required=required, label="انتخابگر پیوند محصول")
    if value:
        try:
            soupsieve.compile(value)
        except (soupsieve.SelectorSyntaxError, ValueError):
            raise ValidationError("انتخابگر CSS معتبر نیست.") from None
    return value


def _crawl_config(
    suggestion,
    *,
    entry_url,
    entry_kind,
    category,
    adapter,
    currency,
    product_selector,
    next_selector,
    product_url_pattern,
    max_pages,
    max_products,
):
    category = _category(category, required=True)
    if adapter not in {"jsonld", "phone-jsonld"} or (
        adapter == "phone-jsonld" and category.slug != "phone"
    ):
        raise ValidationError("استخراج‌گر انتخاب‌شده با دسته‌بندی سازگار نیست.")
    if currency not in {"", "IRR", "IRT"}:
        raise ValidationError("واحد پول فقط می‌تواند ریال، تومان یا نامشخص باشد.")
    entry, _, entry_domain = normalize_site_url(entry_url)
    if entry_domain != suggestion.domain_key:
        raise ValidationError("آدرس شروع کرال باید روی دامنهٔ همین پیشنهاد باشد.")
    if entry_kind not in {"product", "catalog", "sitemap"}:
        raise ValidationError("نوع صفحهٔ شروع کرال معتبر نیست.")
    defaults = {"category": category.slug}
    if currency:
        defaults["currency"] = currency
    config = {
        "defaults": defaults,
        "respect_robots": True,
        "cache_images": True,
        "site_suggestion_id": suggestion.pk,
        "timeout_seconds": 8,
        "retries": 0,
        "max_response_bytes": 2 * 1024 * 1024,
    }
    if entry_kind == "product":
        config["urls"] = [entry]
        return config
    selector = _selector(product_selector, required=entry_kind == "catalog")
    pagination = _selector(next_selector)
    pattern = _text(
        product_url_pattern, 500, required=entry_kind == "sitemap", label="الگوی آدرس محصول"
    )
    if pattern and (
        not pattern.startswith("/")
        or pattern.startswith("//")
        or "\\" in pattern
        or any(char.isspace() or ord(char) < 32 for char in pattern)
    ):
        raise ValidationError("الگوی محصول باید یک مسیر مانند /product/* روی همین سایت باشد.")
    discovery = {
        "catalogs" if entry_kind == "catalog" else "sitemaps": [entry],
        "respect_robots": True,
        "bounded_refresh": True,
        "max_pages": _integer(max_pages, 1, 100, "سقف صفحات کشف"),
        "max_products": _integer(max_products, 1, 1000, "سقف محصولات"),
    }
    if selector:
        discovery["product_selector"] = selector
    if pagination:
        discovery["next_selector"] = pagination
    if pattern:
        discovery["product_url_patterns"] = [pattern]
    config["discovery"] = discovery
    return config


@transaction.atomic
def approve_site_suggestion(
    suggestion_id,
    *,
    actor,
    entry_url,
    entry_kind,
    category,
    adapter="jsonld",
    interval_minutes=360,
    currency="",
    product_selector="",
    next_selector="",
    product_url_pattern="",
    max_pages=20,
    max_products=200,
    review_note="",
):
    _require_reviewer(actor)
    suggestion = SiteSuggestion.objects.select_for_update().get(pk=suggestion_id)
    if suggestion.status == SiteSuggestion.Status.APPROVED:
        return suggestion
    if suggestion.status != SiteSuggestion.Status.PENDING:
        raise ValidationError("این پیشنهاد قبلاً رد شده است و دوباره قابل تأیید نیست.")
    # Check persisted values again: approval must not trust prior public input or
    # arbitrary ORM edits to the proposed address.
    _, origin, domain = normalize_site_url(suggestion.url)
    if (suggestion.origin, suggestion.domain_key) != (origin, domain):
        raise ValidationError("آدرس ذخیره‌شدهٔ پیشنهاد ناسازگار است؛ پیشنهاد نیاز به بررسی دارد.")
    _check_new_domain(domain)
    interval = _integer(interval_minutes, 15, 10080, "فاصلهٔ کرال به دقیقه")
    note = _text(review_note, 2000, label="یادداشت بررسی")
    config = _crawl_config(
        suggestion,
        entry_url=entry_url,
        entry_kind=entry_kind,
        category=category,
        adapter=adapter,
        currency=currency,
        product_selector=product_selector,
        next_selector=next_selector,
        product_url_pattern=product_url_pattern,
        max_pages=max_pages,
        max_products=max_products,
    )
    # An administrator may correct an http/https or leading-www canonical
    # origin before the first crawl. The submitted origin stays as evidence;
    # the pinned client remains strictly bound to the explicitly approved one.
    _, approved_origin, _ = normalize_site_url(entry_url)
    key = f"suggested-{suggestion.pk}"
    if Source.objects.filter(key=key).exists() or Store.objects.filter(slug=key).exists():
        raise ValidationError("شناسهٔ منبع قبلاً استفاده شده است؛ مدیر باید منابع را بررسی کند.")
    store = Store.objects.create(
        name=suggestion.name, slug=key, website=approved_origin, is_demo=False, is_active=True
    )
    now = timezone.now()
    source = Source.objects.create(
        store=store,
        key=key,
        base_url=approved_origin,
        adapter=adapter,
        config=config,
        enabled=True,
        interval_minutes=interval,
        next_crawl_at=now,
        allow_private_hosts=False,
    )
    changed = SiteSuggestion.objects.filter(pk=suggestion.pk, status="pending").update(
        status=SiteSuggestion.Status.APPROVED,
        reviewed_by=actor,
        reviewed_at=now,
        review_note=note,
        source=source,
    )
    if changed != 1:
        raise ValidationError("وضعیت پیشنهاد هم‌زمان تغییر کرده است؛ صفحه را دوباره باز کنید.")
    suggestion.refresh_from_db()
    return suggestion


@transaction.atomic
def reject_site_suggestion(suggestion_id, *, actor, reason):
    _require_reviewer(actor)
    reason = _text(reason, 2000, required=True, label="دلیل رد پیشنهاد")
    suggestion = SiteSuggestion.objects.select_for_update().get(pk=suggestion_id)
    if suggestion.status == SiteSuggestion.Status.REJECTED:
        return suggestion
    if suggestion.status != SiteSuggestion.Status.PENDING:
        raise ValidationError(
            "منبع تأییدشده را نمی‌توان رد کرد؛ برای توقف، خود منبع را غیرفعال کنید."
        )
    changed = SiteSuggestion.objects.filter(pk=suggestion.pk, status="pending").update(
        status=SiteSuggestion.Status.REJECTED,
        reviewed_by=actor,
        reviewed_at=timezone.now(),
        review_note=reason,
    )
    if changed != 1:
        raise ValidationError("وضعیت پیشنهاد هم‌زمان تغییر کرده است؛ صفحه را دوباره باز کنید.")
    suggestion.refresh_from_db()
    return suggestion
