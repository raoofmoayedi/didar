"""Persistent, shared budget for retailer HTTP requests on the application volume."""

import logging
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)
MIB = 1024 * 1024
# Charge an allowance for connection, headers and transport overhead. The host's
# actual network/billing counters remain the authority for total server traffic.
REQUEST_OVERHEAD = 64 * 1024


class TrafficLimitReached(Exception):
    pass


def _limits():
    today = timezone.localdate()
    return {
        "day:" + today.isoformat(): settings.CRAWL_TRAFFIC_DAILY_MIB * MIB,
        "month:" + today.strftime("%Y-%m"): settings.CRAWL_TRAFFIC_MONTHLY_MIB * MIB,
    }


@contextmanager
def _accounting():
    path = Path(settings.DATA_DIR) / "crawl-traffic.sqlite3"
    try:
        with closing(sqlite3.connect(path, timeout=5)) as connection, connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS usage (period TEXT PRIMARY KEY, "
                "charged INTEGER NOT NULL DEFAULT 0, requests INTEGER NOT NULL DEFAULT 0, "
                "completed_body INTEGER NOT NULL DEFAULT 0)"
            )
            connection.execute("BEGIN IMMEDIATE")
            yield connection
    except (sqlite3.Error, OSError) as exc:
        raise TrafficLimitReached("Crawl traffic accounting is unavailable") from exc


def _usage(connection, periods):
    rows = connection.execute(
        "SELECT period, charged, requests, completed_body FROM usage WHERE period IN (?, ?)",
        tuple(periods),
    )
    return {key: (charged, requests, completed) for key, charged, requests, completed in rows}


def remaining_bytes():
    limits = _limits()
    finite = {key: value for key, value in limits.items() if value >= 0}
    if not finite:
        return None
    if 0 in finite.values():
        return 0
    with _accounting() as connection:
        usage = _usage(connection, limits)
    return max(0, min(limit - usage.get(key, (0, 0, 0))[0] for key, limit in finite.items()))


def traffic_available(required_body=1025):
    try:
        remaining = remaining_bytes()
    except TrafficLimitReached:
        return False
    return remaining is None or remaining >= REQUEST_OVERHEAD + required_body


def reserve_request(maximum_body):
    limits = _limits()
    if all(value < 0 for value in limits.values()):
        return None
    reservation = REQUEST_OVERHEAD + maximum_body
    if any(0 <= limit < reservation for limit in limits.values()):
        raise TrafficLimitReached("Crawl traffic budget is paused or exhausted")
    with _accounting() as connection:
        usage = _usage(connection, limits)
        if any(
            0 <= limit < usage.get(key, (0, 0, 0))[0] + reservation for key, limit in limits.items()
        ):
            raise TrafficLimitReached("Crawl traffic budget is exhausted")
        connection.executemany(
            "INSERT INTO usage (period, charged, requests) VALUES (?, ?, 1) "
            "ON CONFLICT(period) DO UPDATE SET charged=charged+excluded.charged, requests=requests+1",
            [(key, reservation) for key in limits],
        )
    return tuple(limits), reservation


def record_completed_response(ticket, body_bytes):
    if ticket is None:
        return
    periods, reservation = ticket
    unused = max(0, reservation - REQUEST_OVERHEAD - body_bytes)
    try:
        with _accounting() as connection:
            connection.executemany(
                "UPDATE usage SET charged=charged-?, completed_body=completed_body+? WHERE period=?",
                [(unused, body_bytes, key) for key in periods],
            )
    except TrafficLimitReached:
        # The full reservation is already charged. A failed refund cannot allow
        # a request to spend unaccounted budget.
        logger.warning("Crawl traffic reservation could not be settled")


def traffic_status():
    limits = _limits()
    with _accounting() as connection:
        usage = _usage(connection, limits)
    return {
        key: {
            "limit_bytes": None if limit < 0 else limit,
            "charged_bytes": usage.get(key, (0, 0, 0))[0],
            "requests": usage.get(key, (0, 0, 0))[1],
            "completed_body_bytes": usage.get(key, (0, 0, 0))[2],
        }
        for key, limit in limits.items()
    }
