from catalog.models import CatalogProduct, Category, CrawlRun, Offer, Report, ReviewTask, Store


def dashboard_stats():
    return {
        "products": CatalogProduct.objects.filter(is_active=True).count(),
        "categories": Category.objects.count(),
        "stores": Store.objects.filter(is_active=True).count(),
        "offers": Offer.objects.count(),
        "pending_reviews": ReviewTask.objects.filter(status="pending").count(),
        "open_reports": Report.objects.filter(status="new").count(),
        "failed_crawls": CrawlRun.objects.filter(status="failed").count(),
    }
