from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import path, re_path, reverse_lazy
from django.views.decorators.cache import never_cache

from web import account_views, review_views, site_views, views

urlpatterns = [
    path("suggest-site/", site_views.site_suggest, name="site_suggest"),
    path(
        "suggest-site/received/",
        site_views.site_suggestion_received,
        name="site_suggestion_received",
    ),
    path("operations/sites/", site_views.site_suggestions, name="site_suggestions"),
    path("operations/sites/add/", site_views.admin_add_site, name="admin_add_site"),
    path(
        "operations/sites/<int:pk>/",
        site_views.site_suggestion_detail,
        name="site_suggestion_detail",
    ),
    path("operations/sites/<int:pk>/approve/", site_views.approve_site, name="approve_site"),
    path("operations/sites/<int:pk>/reject/", site_views.reject_site, name="reject_site"),
    path("", views.home, name="home"),
    re_path(
        r"^product-images/(?P<key>[0-9a-f]{64})\.(?P<extension>jpg|png|webp|gif|avif)$",
        views.product_image,
        name="product_image",
    ),
    re_path(
        r"^product-thumbnails/(?P<key>[0-9a-f]{64})/(?P<version>[0-9a-f]{16})\.webp$",
        views.product_thumbnail,
        name="product_thumbnail",
    ),
    path("search/", views.search, name="search"),
    path("category/<slug:category_slug>/", views.search, name="category"),
    path("product/<int:pk>/", views.product_detail, name="product"),
    path("product/<int:pk>/rating/", views.rate_product, name="rate_product"),
    path("compare/", views.compare, name="compare"),
    path("store/<slug:slug>/", views.store_detail, name="store"),
    path("reports/", views.submit_report, name="report"),
    path("offers/<int:pk>/visit/", views.visit_offer, name="visit_offer"),
    path("offer/<int:pk>/", views.offer_detail, name="offer"),
    path(
        "clothing/<int:page_id>/<int:seller_id>/",
        views.clothing_group_detail,
        name="clothing_group",
    ),
    path("operations/", views.operations, name="operations"),
    path("operations/review/<int:pk>/", review_views.review_detail, name="review_detail"),
    path(
        "operations/review/<int:pk>/label-mapping/",
        review_views.review_label_mapping,
        name="review_label_mapping",
    ),
    path("operations/reviews/<int:pk>/", review_views.review_action, name="review_action"),
    path("operations/decisions/<int:pk>/", review_views.decision_detail, name="decision_detail"),
    path("operations/decisions/<int:pk>/undo/", review_views.undo_match, name="undo_match"),
    path("operations/merge/", views.merge, name="merge"),
    path("operations/reports/<int:pk>/resolve/", views.resolve_report, name="resolve_report"),
    path(
        "accounts/login/",
        account_views.AccountLoginView.as_view(template_name="registration/login.html"),
        name="login",
    ),
    path("accounts/signup/", account_views.signup, name="signup"),
    path("accounts/sms/", account_views.sms_login, name="sms_login"),
    path("accounts/sms/verify/", account_views.sms_verify, name="sms_verify"),
    path("accounts/", account_views.account, name="account"),
    path(
        "accounts/password-change/",
        never_cache(
            auth_views.PasswordChangeView.as_view(
                template_name="registration/password_change_form.html",
                success_url=reverse_lazy("password_change_done"),
            )
        ),
        name="password_change",
    ),
    path(
        "accounts/password-change/done/",
        never_cache(
            auth_views.PasswordChangeDoneView.as_view(
                template_name="registration/password_change_done.html"
            )
        ),
        name="password_change_done",
    ),
    path("accounts/logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("admin/", admin.site.urls),
    path("api/search/", views.api_search, name="api_search"),
    path("api/products/<int:pk>/", views.api_product, name="api_product"),
    path("api/products/<int:pk>/history/", views.api_history, name="api_history"),
    path("api/health/", views.health, name="health"),
]
