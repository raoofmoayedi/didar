from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, router
from django.utils import timezone


class ImmutableHistoryQuerySet(models.QuerySet):
    """Append-only evidence through the public ORM mutation APIs."""

    def update(self, **kwargs):
        nullable = getattr(self.model, "nullable_history_fields", ())
        if kwargs and all(key in nullable and value is None for key, value in kwargs.items()):
            return super().update(**kwargs)
        raise ValidationError("Historical evidence is immutable; append a new record instead.")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValidationError("Historical evidence cannot be bulk-updated.")

    def delete(self):
        raise ValidationError("Historical evidence cannot be deleted.")

    def _raw_delete(self, using):
        # Stop the deletion collector's fast path. Database flush uses SQL directly.
        raise ValidationError("Historical evidence cannot be deleted.")

    def bulk_create(
        self,
        objs,
        batch_size=None,
        ignore_conflicts=False,
        update_conflicts=False,
        update_fields=None,
        unique_fields=None,
    ):
        if update_conflicts:
            raise ValidationError("Historical evidence cannot be replaced by an upsert.")
        records = super().bulk_create(
            objs,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            update_conflicts=False,
            update_fields=update_fields,
            unique_fields=unique_fields,
        )
        for record in records:
            record._history_original_pk = record.pk
        return records


class ImmutableHistory(models.Model):
    """Existing values, including nested JSON and foreign keys, are immutable.

    An unchanged save is a no-op. Corrected source evidence is a new history row.
    Raw SQL and migrations remain administrative escape hatches, not application
    interfaces; database access must remain restricted in production.
    """

    objects = ImmutableHistoryQuerySet.as_manager()

    class Meta:
        abstract = True

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        instance._history_original_pk = instance.pk
        return instance

    def _validate_history_changes(self, persisted, changed):
        if changed:
            raise ValidationError("Historical evidence is immutable: " + ", ".join(changed))

    def save_base(
        self, raw=False, force_insert=False, force_update=False, using=None, update_fields=None
    ):
        # Both normal save() and Django's lower-level save_base() use this guard.
        original_pk = getattr(self, "_history_original_pk", self.pk)
        if original_pk != self.pk:
            raise ValidationError("Historical evidence identity cannot be changed.")
        database = using or router.db_for_write(type(self), instance=self)
        field_names = [field.attname for field in self._meta.concrete_fields]
        persisted = None
        if self.pk is not None:
            persisted = (
                type(self)
                ._base_manager.using(database)
                .filter(pk=self.pk)
                .values(*field_names)
                .first()
            )
        if persisted is not None:
            written = {
                field.attname
                for field in self._meta.concrete_fields
                if update_fields is None
                or field.name in update_fields
                or field.attname in update_fields
            }
            changed = [name for name in written if getattr(self, name) != persisted[name]]
            self._validate_history_changes(persisted, changed)
            if not changed:
                self._state.adding = False
                self._state.db = database
                self._history_original_pk = self.pk
                return None
        elif not self._state.adding:
            raise ValidationError(
                "A removed historical record cannot be recreated by saving a stale object."
            )
        result = super().save_base(
            raw=raw,
            force_insert=force_insert,
            force_update=force_update,
            using=database,
            update_fields=update_fields,
        )
        self._history_original_pk = self.pk
        return result

    def delete(self, using=None, keep_parents=False):
        raise ValidationError("Historical evidence cannot be deleted.")


class Category(models.Model):
    slug = models.SlugField(unique=True)
    name = models.CharField(max_length=100)
    icon = models.CharField(max_length=30, default="box")
    order = models.PositiveIntegerField(default=0)
    schema_version = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["order", "name"]

    def __str__(self):
        return self.name


class Store(models.Model):
    name = models.CharField(max_length=150)
    slug = models.SlugField(unique=True)
    website = models.URLField(blank=True)
    is_demo = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class Source(models.Model):
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="sources")
    key = models.SlugField(unique=True)
    base_url = models.URLField(blank=True)
    adapter = models.CharField(max_length=30, default="jsonld")
    config = models.JSONField(default=dict, blank=True)
    enabled = models.BooleanField(default=True)
    interval_minutes = models.PositiveIntegerField(default=360)
    last_crawled_at = models.DateTimeField(null=True, blank=True)
    next_crawl_at = models.DateTimeField(default=timezone.now)
    crawl_lease_token = models.CharField(max_length=64, blank=True, default="")
    crawl_lease_expires_at = models.DateTimeField(null=True, blank=True)
    allow_private_hosts = models.BooleanField(default=False)

    def __str__(self):
        return self.key


class SiteSuggestion(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "در انتظار بررسی"
        APPROVED = "approved", "تأییدشده"
        REJECTED = "rejected", "ردشده"

    name = models.CharField(max_length=150)
    url = models.URLField(max_length=1000)
    origin = models.URLField(max_length=200)
    domain_key = models.CharField(max_length=253, unique=True)
    category = models.ForeignKey(Category, on_delete=models.PROTECT, null=True, blank=True)
    notes = models.TextField(max_length=2000, blank=True)
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="site_suggestions",
    )
    submitted_at = models.DateTimeField(default=timezone.now)
    submitted_via = models.CharField(
        max_length=20,
        choices=[("public", "کاربر سایت"), ("admin", "مدیریت"), ("discovery", "کشف خودکار")],
        default="public",
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_site_suggestions",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.TextField(max_length=2000, blank=True)
    source = models.OneToOneField(
        Source, on_delete=models.PROTECT, related_name="site_suggestion", null=True, blank=True
    )

    class Meta:
        ordering = ["-submitted_at", "-pk"]
        permissions = [("review_sitesuggestion", "Can approve or reject site suggestions")]
        indexes = [models.Index(fields=["status", "submitted_at"])]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(status="pending", source__isnull=True, reviewed_at__isnull=True)
                    | models.Q(status="approved", source__isnull=False, reviewed_at__isnull=False)
                    | models.Q(status="rejected", source__isnull=True, reviewed_at__isnull=False)
                ),
                name="site_suggestion_review_state",
            )
        ]

    def __str__(self):
        return self.name


class MerchantDiscoveryRun(models.Model):
    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, default="running")
    candidates = models.JSONField(default=list, blank=True)
    sources = models.JSONField(default=list, blank=True)
    errors = models.JSONField(default=list, blank=True)


class CrawlRun(models.Model):
    source = models.ForeignKey(Source, on_delete=models.PROTECT, related_name="runs")
    status = models.CharField(max_length=20, default="running")
    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)
    discovered = models.PositiveIntegerField(default=0)
    processed = models.PositiveIntegerField(default=0)
    failed = models.PositiveIntegerField(default=0)
    errors = models.JSONField(default=list, blank=True)
    coverage = models.JSONField(default=dict, blank=True)


class ProductFamily(models.Model):
    category = models.ForeignKey(Category, on_delete=models.PROTECT, related_name="families")
    title = models.CharField(max_length=255)
    brand = models.CharField(max_length=100)
    model = models.CharField(max_length=150)
    key = models.CharField(max_length=64, unique=True)

    def __str__(self):
        return self.title


class CatalogProduct(models.Model):
    category = models.ForeignKey(Category, on_delete=models.PROTECT, related_name="products")
    family = models.ForeignKey(
        ProductFamily, on_delete=models.PROTECT, related_name="products", null=True, blank=True
    )
    title = models.CharField(max_length=255)
    brand = models.CharField(max_length=100)
    model = models.CharField(max_length=150)
    attributes = models.JSONField(default=dict)
    identity_key = models.CharField(max_length=64, unique=True)
    image_url = models.CharField(max_length=500, blank=True)
    description = models.TextField(blank=True)
    is_demo = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["category", "brand"])]

    def __str__(self):
        return self.title


class RetailerProductPage(models.Model):
    source = models.ForeignKey(Source, on_delete=models.PROTECT, related_name="pages")
    external_id = models.CharField(max_length=200)
    url = models.URLField(max_length=1000)
    title = models.CharField(max_length=500, blank=True)
    last_seen_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["source", "external_id"], name="unique_source_page")
        ]


class PageSnapshot(ImmutableHistory):
    page = models.ForeignKey(RetailerProductPage, on_delete=models.PROTECT, related_name="snapshots")
    content_hash = models.CharField(max_length=64)
    raw_data = models.JSONField(default=dict)
    fetched_at = models.DateTimeField(default=timezone.now)
    parser_version = models.CharField(max_length=40, default="1")

    class Meta:
        base_manager_name = "objects"
        constraints = [
            models.UniqueConstraint(
                fields=["page", "content_hash"], name="unique_page_snapshot_content"
            )
        ]


class RetailerVariant(models.Model):
    page = models.ForeignKey(RetailerProductPage, on_delete=models.PROTECT, related_name="variants")
    external_id = models.CharField(max_length=200)
    revision = models.PositiveIntegerField(default=1)
    category = models.ForeignKey(Category, on_delete=models.PROTECT)
    title = models.CharField(max_length=500)
    brand = models.CharField(max_length=100)
    model = models.CharField(max_length=150)
    attributes = models.JSONField(default=dict)
    image_url = models.CharField(max_length=500, blank=True)
    image_color_confirmed = models.BooleanField(default=False)
    identity_hash = models.CharField(max_length=64)
    is_current = models.BooleanField(default=True)
    product = models.ForeignKey(
        CatalogProduct, on_delete=models.PROTECT, related_name="variants", null=True, blank=True
    )
    status = models.CharField(max_length=20, default="unmatched")
    human_verified = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["page", "external_id", "revision"], name="unique_source_variant_revision"
            ),
            models.UniqueConstraint(
                fields=["page", "external_id"],
                condition=models.Q(is_current=True),
                name="unique_current_source_variant",
            ),
        ]

    def __str__(self):
        return self.title


class Offer(models.Model):
    variant = models.ForeignKey(RetailerVariant, on_delete=models.PROTECT, related_name="offers")
    seller = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="offers")
    merchant_name = models.CharField(max_length=150, blank=True)
    price_toman = models.PositiveBigIntegerField(null=True, blank=True)
    shipping_toman = models.PositiveBigIntegerField(null=True, blank=True)
    price_kind = models.CharField(max_length=30, default="cash")
    condition = models.CharField(max_length=30, default="new")
    availability = models.CharField(max_length=30, default="in_stock")
    color = models.CharField(max_length=60, blank=True)
    warranty = models.CharField(max_length=150, blank=True)
    registration = models.CharField(max_length=30, default="not_applicable")
    last_seen_at = models.DateTimeField(default=timezone.now)

    @property
    def display_seller(self):
        return self.merchant_name or self.seller.name

    @property
    def public_condition(self):
        from catalog.condition import public_condition

        return public_condition(self.condition)

    @property
    def registration_assumed(self):
        from catalog.registration import assumes_registration

        return self.registration not in {"registered", "unregistered"} and assumes_registration(
            self.variant.category.slug, self.variant.brand, self.variant.model
        )

    @property
    def public_registration(self):
        return "registered" if self.registration_assumed else self.registration

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["variant", "seller"], name="unique_variant_seller_offer"
            )
        ]


class PriceRecord(ImmutableHistory):
    offer = models.ForeignKey(Offer, on_delete=models.PROTECT, related_name="observations")
    snapshot = models.ForeignKey(PageSnapshot, on_delete=models.PROTECT, null=True, blank=True)
    price_toman = models.PositiveBigIntegerField(null=True, blank=True)
    availability = models.CharField(max_length=30)
    conditions = models.JSONField(default=dict)
    observed_at = models.DateTimeField(default=timezone.now)
    event_key = models.CharField(max_length=100, unique=True)

    class Meta:
        base_manager_name = "objects"
        ordering = ["observed_at"]


class MatchDecision(ImmutableHistory):
    # Removing a user may clear actor attribution, but cannot rewrite its identity.
    nullable_history_fields = ("actor", "actor_id")
    variant = models.ForeignKey(RetailerVariant, on_delete=models.PROTECT, related_name="decisions")
    product = models.ForeignKey(
        CatalogProduct, on_delete=models.PROTECT, null=True, blank=True, related_name="match_decisions"
    )
    previous_product = models.ForeignKey(
        CatalogProduct,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="previous_decisions",
    )
    method = models.CharField(max_length=30)
    decision = models.CharField(max_length=30)
    score = models.FloatField(null=True, blank=True)
    evidence = models.JSONField(default=dict)
    reason = models.TextField(blank=True)
    model_version = models.CharField(max_length=100, blank=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True
    )
    created_at = models.DateTimeField(default=timezone.now)
    reverted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        base_manager_name = "objects"

    def _validate_history_changes(self, persisted, changed):
        forbidden = [
            name
            for name in changed
            if not (
                name == "actor_id"
                and self.actor_id is None
                or name == "reverted_at"
                and persisted[name] is None
                and self.reverted_at is not None
            )
        ]
        super()._validate_history_changes(persisted, forbidden)


class ReviewTask(models.Model):
    variant = models.ForeignKey(RetailerVariant, on_delete=models.PROTECT, related_name="reviews")
    suggested_product = models.ForeignKey(
        CatalogProduct, on_delete=models.PROTECT, null=True, blank=True
    )
    status = models.CharField(max_length=20, default="pending")
    reason = models.TextField()
    evidence = models.JSONField(default=dict)
    created_at = models.DateTimeField(default=timezone.now)
    resolved_at = models.DateTimeField(null=True, blank=True)


class MatchLabel(models.Model):
    variant = models.ForeignKey(RetailerVariant, on_delete=models.PROTECT)
    product = models.ForeignKey(CatalogProduct, on_delete=models.PROTECT)
    label = models.CharField(max_length=20)
    decision = models.ForeignKey(
        MatchDecision, on_delete=models.PROTECT, null=True, blank=True, related_name="labels"
    )
    is_active = models.BooleanField(default=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True
    )
    created_at = models.DateTimeField(default=timezone.now)


class ModelRun(ImmutableHistory):
    version = models.CharField(max_length=100, unique=True)
    metrics = models.JSONField(default=dict)
    artifact_path = models.CharField(max_length=500)
    dataset_kind = models.CharField(max_length=40, default="synthetic")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        base_manager_name = "objects"


class AIResult(models.Model):
    cache_key = models.CharField(max_length=64, unique=True)
    model = models.CharField(max_length=100)
    result = models.JSONField(default=dict)
    status = models.CharField(max_length=30)
    tokens = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(default=timezone.now)


class Report(models.Model):
    product = models.ForeignKey(CatalogProduct, on_delete=models.PROTECT, null=True, blank=True)
    store = models.ForeignKey(Store, on_delete=models.PROTECT, null=True, blank=True)
    kind = models.CharField(max_length=30)
    message = models.TextField()
    status = models.CharField(max_length=20, default="new")
    resolution = models.TextField(blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    resolved_at = models.DateTimeField(null=True, blank=True)


class ProductRating(models.Model):
    product = models.ForeignKey(CatalogProduct, on_delete=models.CASCADE, related_name="ratings")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    score = models.PositiveSmallIntegerField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["product", "user"], name="unique_user_product_rating"),
            models.CheckConstraint(
                condition=models.Q(score__gte=1, score__lte=5), name="product_rating_score_range"
            ),
        ]


class InteractionEvent(models.Model):
    product = models.ForeignKey(CatalogProduct, on_delete=models.CASCADE, related_name="events")
    kind = models.CharField(max_length=20)
    session_hash = models.CharField(max_length=64)
    day = models.DateField(default=timezone.localdate)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["product", "kind", "session_hash", "day"], name="unique_daily_interaction"
            )
        ]
