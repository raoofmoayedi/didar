"""SSH-connected stdio bridge; no HTTP endpoint or external socket is opened."""

import json
import re
import sys
import threading
import time

from django.core.management.base import BaseCommand, CommandError

from catalog.services.search_relay import (
    CHANNEL,
    HEARTBEAT,
    HEARTBEAT_TTL,
    MAX_BYTES,
    REPLY,
    connection,
)


class Command(BaseCommand):
    help = "Run the private search inference bridge over authenticated stdio."

    def handle(self, *args, **options):
        stopped = threading.Event()
        last_heartbeat = time.monotonic()

        def read_replies():
            nonlocal last_heartbeat
            try:
                with connection() as client:
                    for line in sys.stdin:
                        if len(line.encode()) > MAX_BYTES:
                            continue
                        try:
                            reply = json.loads(line)
                            if reply == {"heartbeat": True}:
                                last_heartbeat = time.monotonic()
                                client.set(HEARTBEAT, "1", ex=HEARTBEAT_TTL)
                                continue
                            job_id = reply["id"]
                            if not isinstance(job_id, str) or not re.fullmatch(
                                r"[0-9a-f]{32}", job_id
                            ):
                                continue
                            client.publish(REPLY + job_id, json.dumps(reply, ensure_ascii=False))
                        except (ValueError, TypeError, KeyError):
                            continue
            finally:
                stopped.set()

        with connection() as client, client.pubsub() as jobs:
            # Exactly one local worker owns the subscription. Avoid duplicate paid calls.
            lock = client.lock("didar:search-relay:bridge-lock", timeout=15)
            if not lock.acquire(blocking=False):
                raise CommandError("A search relay is already connected.")
            try:
                jobs.subscribe(CHANNEL)
                jobs.get_message(timeout=0.5)
                threading.Thread(target=read_replies, daemon=True).start()
                print('{"ready":true}', flush=True)
                refresh = time.monotonic() + 5
                while not stopped.is_set():
                    if time.monotonic() - last_heartbeat >= HEARTBEAT_TTL:
                        break
                    message = jobs.get_message(timeout=0.5)
                    if time.monotonic() >= refresh:
                        lock.reacquire()
                        refresh = time.monotonic() + 5
                    if message and message["type"] == "message":
                        data = message["data"]
                        if len(data.encode()) <= MAX_BYTES:
                            print(data, flush=True)
            finally:
                if lock.owned():
                    lock.release()
