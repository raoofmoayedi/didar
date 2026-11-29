from django.apps import AppConfig


class IngestionConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "ingestion"

    def ready(self):
        from .clothing_crawler import ClothingCrawler
        from .crawlers import CrawlerRegistry
        from .modiseh_crawler import ModisehCrawler
        from .phone_crawler import PhoneJSONLDCrawler
        from .retailers import FarnaaCrawler, TechnolifeCrawler

        for name, crawler in [
            ("clothing", ClothingCrawler),
            ("modiseh", ModisehCrawler),
            ("technolife", TechnolifeCrawler),
            ("farnaa", FarnaaCrawler),
            ("phone-jsonld", PhoneJSONLDCrawler),
        ]:
            if name not in CrawlerRegistry.names():
                CrawlerRegistry.register(name, crawler)
