"""Private search-intent delegation over the existing Redis/SSH connection.

Pub/sub carries transient jobs, not a persisted queue of user queries.
The worker provides no public listener or arbitrary HTTP forwarding.
"""

import json
import time
import uuid

import redis
from django.conf import settings
from django.utils import timezone

CHANNEL = "didar:search-relay:jobs"
REPLY = "didar:search-relay:result:"
HEARTBEAT = "didar:search-relay:heartbeat"
HEARTBEAT_TTL = 12
NAMES = {"search_controls", "search_intent", "search_spelling", "search_compare"}
MAX_BYTES = 64_000


def connection():
    return redis.Redis.from_url(
        settings.CELERY_BROKER_URL,
        decode_responses=True,
        socket_connect_timeout=0.5,
        socket_timeout=1,
    )


def reserve_paid():
    """Count every attempt across both inference hosts, including after restarts."""
    key = f"didar:search-relay:quota:{timezone.localdate().isoformat()}"
    try:
        with connection() as client, client.pipeline() as pipe:
            count, _ = pipe.incr(key).expire(key, 48 * 3600).execute()
        return count <= settings.SEARCH_LLM_PAID_DAILY_LIMIT
    except redis.RedisError:
        return False


def relay_request(*, payload, system, schema, name, model, max_tokens, timeout, paid):
    if name not in NAMES or timeout < 0.5:
        return None
    job_id = uuid.uuid4().hex
    deadline = time.monotonic() + timeout
    job = json.dumps(
        {
            "id": job_id,
            "name": name,
            "payload": payload,
            "system": system,
            "schema": schema,
            "model": model,
            "max_tokens": max_tokens,
            "timeout": min(timeout, 5),
            "expires_at": time.time() + timeout,
        },
        ensure_ascii=False,
    )
    if len(job.encode()) > MAX_BYTES:
        return None
    try:
        with connection() as client, client.pubsub() as replies:
            if not client.pubsub_numsub(CHANNEL)[0][1] or not client.exists(HEARTBEAT):
                return None
            replies.subscribe(REPLY + job_id)
            ack = replies.get_message(timeout=0.5)
            if not ack or ack["type"] != "subscribe":
                return None
            if paid and not reserve_paid():
                return None
            if not client.publish(CHANNEL, job):
                return None
            while (remaining := deadline - time.monotonic()) > 0:
                message = replies.get_message(timeout=min(remaining, 0.25))
                if message and message["type"] == "message":
                    raw = message["data"]
                    if len(raw.encode()) > MAX_BYTES:
                        return None
                    reply = json.loads(raw)
                    return reply.get("result") if isinstance(reply, dict) else None
    except (redis.RedisError, ValueError, TypeError):
        return None
    return None
