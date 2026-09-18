from catalog.models import Category


def navigation(request):
    return {"nav_categories": Category.objects.all(), "site_name": "دیدار"}
