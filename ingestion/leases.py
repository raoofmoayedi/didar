"""Lease fencing shared by scheduler tasks and short ingestion transactions."""

from django.utils import timezone


class CrawlLeaseLost(RuntimeError):
    """This worker no longer owns the source and must stop persisting records."""


def assert_crawl_lease(source, token):
    if (
        not token
        or source.crawl_lease_token != token
        or source.crawl_lease_expires_at is None
        or source.crawl_lease_expires_at <= timezone.now()
    ):
        raise CrawlLeaseLost(f"Crawl lease lost for source {source.key}")
