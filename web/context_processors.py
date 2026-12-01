from catalog.models import Category
from catalog.services.visibility import catalog_categories


def navigation(request):
    return {"nav_categories": Category.objects.filter(catalog_categories()), "site_name": "دیدار"}
