"""Retailer fetching is allowed only from midnight to 06:00 in Iran."""

from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

TEHRAN = ZoneInfo("Asia/Tehran")


class CrawlWindowClosed(RuntimeError):
    """A scheduled pause, not a retailer or parser failure."""


def crawl_window_remaining(now=None):
    if not getattr(settings, "CRAWL_NIGHT_ONLY", True):
        return None
    local = timezone.localtime(now or timezone.now(), TEHRAN)
    if not 0 <= local.hour < 6:
        return 0.0
    close = local.replace(hour=6, minute=0, second=0, microsecond=0)
    return (close - local).total_seconds()


def crawl_window_open(now=None):
    remaining = crawl_window_remaining(now)
    return remaining is None or remaining > 0


def require_crawl_window(minimum_seconds=0):
    remaining = crawl_window_remaining()
    if remaining is not None and (remaining <= 0 or remaining < minimum_seconds):
        raise CrawlWindowClosed("Retailer crawling is paused outside 00:00–06:00 Asia/Tehran")
    return remaining
