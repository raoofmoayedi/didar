from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.urls import reverse
from django.utils.html import format_html

from catalog import models


class MetadataOnlyAdmin(admin.ModelAdmin):
    """Correct identity in source records and re-ingest to preserve revision history.

    Direct technical edits would bypass identity hashes, matching validation and
    immutable evidence. Only display metadata is editable here.
    """

    editable_metadata = ("title", "image_url")

    def get_readonly_fields(self, request, obj=None):
        return [
            field.name
            for field in self.model._meta.concrete_fields
            if field.name not in self.editable_metadata
        ] + ["identity_edit_policy"]

    @admin.display(description="اصلاح مشخصات فنی")
    def identity_edit_policy(self, obj):
        return (
            "برای تکمیل یا اصلاح مشخصات، رکورد منبع را اصلاح و دوباره دریافت کنید. "
            "تغییر هویت از مسیر دریافت، نسخه جدید و سابقه قابل بررسی ایجاد می‌کند. "
            "تطبیق، رد، بازگردانی و ادغام را در صفحه عملیات انجام دهید."
        )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        return {}

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        if request.method == "POST":
            protected = {
                name
                for field in self.model._meta.concrete_fields
                if field.name not in self.editable_metadata
                for name in (field.name, field.attname)
            }
            if protected.intersection(request.POST):
                raise PermissionDenied(
                    "Technical identity and matching state must be changed through domain services."
                )
        return super().changeform_view(request, object_id, form_url, extra_context)


@admin.register(models.CatalogProduct)
class ProductAdmin(MetadataOnlyAdmin):
    editable_metadata = ("title", "description", "image_url")
    list_display = ["title", "category", "brand", "is_demo", "is_active"]
    list_filter = ["category", "is_demo", "is_active"]
    search_fields = ["title", "brand", "model"]


@admin.register(models.RetailerVariant)
class VariantAdmin(MetadataOnlyAdmin):
    list_display = ["title", "category", "revision", "status", "human_verified"]
    list_filter = ["status", "category"]

    def save_model(self, request, obj, form, change):
        if "image_url" in form.changed_data:
            obj.image_color_confirmed = False
        super().save_model(request, obj, form, change)


@admin.register(models.Category)
class CategoryAdmin(MetadataOnlyAdmin):
    editable_metadata = ("name", "icon", "order")
    list_display = ["name", "slug", "schema_version", "order"]


@admin.register(models.ProductFamily)
class FamilyAdmin(MetadataOnlyAdmin):
    editable_metadata = ("title",)
    list_display = ["title", "category", "brand", "model"]


@admin.register(models.RetailerProductPage)
class PageAdmin(MetadataOnlyAdmin):
    editable_metadata = ("title",)
    list_display = ["title", "source", "external_id", "last_seen_at"]


class ReadOnlyAuditAdmin(admin.ModelAdmin):
    """Audit evidence is inspectable; writes occur through domain services only."""

    def get_readonly_fields(self, request, obj=None):
        return [field.name for field in self.model._meta.concrete_fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        return {}


@admin.register(models.Offer)
class OfferAdmin(ReadOnlyAuditAdmin):
    list_display = ["id", "variant", "seller", "price_toman", "availability", "last_seen_at"]
    list_filter = ["availability", "price_kind", "condition"]
    search_fields = ["variant__title", "seller__name"]


@admin.register(models.PageSnapshot)
class SnapshotAdmin(ReadOnlyAuditAdmin):
    list_display = ["id", "page", "content_hash", "fetched_at", "parser_version"]
    search_fields = ["content_hash", "page__url"]
    list_filter = ["parser_version"]


@admin.register(models.PriceRecord)
class ObservationAdmin(ReadOnlyAuditAdmin):
    list_display = ["id", "offer", "price_toman", "availability", "observed_at"]
    list_filter = ["availability"]
    search_fields = ["event_key"]


@admin.register(models.MatchDecision)
class DecisionAdmin(ReadOnlyAuditAdmin):
    list_display = [
        "id",
        "variant",
        "product",
        "decision",
        "method",
        "score",
        "actor",
        "created_at",
        "reverted_at",
    ]
    list_filter = ["decision", "method"]
    search_fields = ["variant__title", "product__title", "reason", "model_version"]


@admin.register(models.AIResult)
class AIResultAdmin(ReadOnlyAuditAdmin):
    list_display = ["id", "model", "status", "tokens", "created_at"]
    list_filter = ["model", "status"]
    search_fields = ["cache_key"]


@admin.register(models.ModelRun)
class ModelRunAdmin(ReadOnlyAuditAdmin):
    list_display = ["version", "dataset_kind", "created_at"]
    list_filter = ["dataset_kind"]
    search_fields = ["version"]


@admin.register(models.CrawlRun)
class CrawlRunAdmin(ReadOnlyAuditAdmin):
    list_display = ["source", "status", "started_at", "finished_at", "processed", "failed"]


@admin.register(models.Source)
class SourceAdmin(admin.ModelAdmin):
    list_display = ["key", "store", "adapter", "enabled", "last_crawled_at", "next_crawl_at"]
    list_filter = ["adapter", "enabled", "store__is_demo"]
    readonly_fields = ["crawl_lease_token", "crawl_lease_expires_at", "last_crawled_at"]

    def save_model(self, request, obj, form, change):
        if not change:
            return super().save_model(request, obj, form, change)
        # Do not overwrite a worker lease obtained while an admin form was open.
        editable = {field.name for field in self.model._meta.concrete_fields} - set(
            self.readonly_fields
        )
        obj.save(update_fields=[name for name in form.changed_data if name in editable])


@admin.register(models.ReviewTask)
class ReviewTaskAdmin(ReadOnlyAuditAdmin):
    list_display = ["variant", "status", "suggested_product", "created_at"]
    list_filter = ["status"]


for model in [
    models.Store,
    models.Report,
]:
    admin.site.register(model)


@admin.register(models.MerchantDiscoveryRun)
class MerchantDiscoveryRunAdmin(ReadOnlyAuditAdmin):
    list_display = ["started_at", "finished_at", "status"]
    list_filter = ["status"]


@admin.register(models.SiteSuggestion)
class SiteSuggestionAdmin(ReadOnlyAuditAdmin):
    list_display = ["name", "domain_key", "status", "submitted_via", "submitted_at", "review_link"]
    list_filter = ["status", "submitted_via", "category"]
    search_fields = ["name", "domain_key"]

    @admin.display(description="بررسی پیشنهاد")
    def review_link(self, obj):
        return format_html(
            '<a href="{}">بررسی و تنظیم دریافت</a>',
            reverse("site_suggestion_detail", args=[obj.pk]),
        )
