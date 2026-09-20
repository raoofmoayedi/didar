from django.contrib import admin
from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth import views as auth_views
from django.urls import path

from web import review_views, views

urlpatterns = [
    path("", views.home, name="home"),
    path("search/", views.search, name="search"),
    path("category/<slug:category_slug>/", views.search, name="category"),
    path("product/<int:pk>/", views.product_detail, name="product"),
    path("compare/", views.compare, name="compare"),
    path("store/<slug:slug>/", views.store_detail, name="store"),
    path("reports/", views.submit_report, name="report"),
    path("offers/<int:pk>/visit/", views.visit_offer, name="visit_offer"),
    path("offer/<int:pk>/", views.offer_detail, name="offer"),
    path("operations/", views.operations, name="operations"),
    path("operations/review/<int:pk>/", review_views.review_detail, name="review_detail"),
    path("operations/reviews/<int:pk>/", review_views.review_action, name="review_action"),
    path("operations/decisions/<int:pk>/", review_views.decision_detail, name="decision_detail"),
    path("operations/decisions/<int:pk>/undo/", review_views.undo_match, name="undo_match"),
    path("operations/merge/", views.merge, name="merge"),
    path("operations/reports/<int:pk>/resolve/", views.resolve_report, name="resolve_report"),
    path(
        "accounts/login/",
        auth_views.LoginView.as_view(
            template_name="registration/login.html",
            authentication_form=AdminAuthenticationForm,
        ),
        name="login",
    ),
    path("accounts/logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("admin/", admin.site.urls),
    path("api/search/", views.api_search, name="api_search"),
    path("api/products/<int:pk>/", views.api_product, name="api_product"),
    path("api/products/<int:pk>/history/", views.api_history, name="api_history"),
    path("api/health/", views.health, name="health"),
]
