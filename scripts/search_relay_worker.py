"""Connect a trusted operator workstation to Didar's private search worker.

Only search requests with the configured model are accepted; this is not a
general proxy, and no network listener is created on the workstation.
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")


def main():
    import django
    from django.conf import settings

    config = json.loads((ROOT / ".runtime/openrouter-config.json").read_text(encoding="utf-8-sig"))
    for key in (
        "LLM_PROVIDER",
        "LLM_BASE_URL",
        "LLM_MODEL",
        "LLM_RESPONSE_FORMAT",
        "SEARCH_LLM_MODEL",
        "SEARCH_LLM_ALLOW_PAID",
    ):
        os.environ[key] = str(config[key])
    os.environ["LLM_API_KEY"] = (ROOT / ".runtime/openrouter-key").read_text().strip()
    django.setup()

    from catalog.services.search_relay import MAX_BYTES, NAMES
    from matching.llm import AdjudicationUnavailable, _configuration, request_structured_json

    key, model, url, provider, fmt, _ = _configuration(free_only=True, search=True)
    if provider != "openrouter" or model != settings.SEARCH_LLM_MODEL:
        raise SystemExit("The configured search provider/model is not permitted.")

    cmd = [
        "ssh.exe",
        "-T",
        "-i",
        str(ROOT / ".runtime/ssh/didar_deploy"),
        "-o",
        f"UserKnownHostsFile={ROOT / '.runtime/ssh/known_hosts'}",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=2",
        "root@87.107.5.209",
        "docker exec -i didar-staging-web-1 python manage.py search_relay_bridge",
    ]
    write_lock = threading.Lock()
    slots = threading.BoundedSemaphore(2)

    def send(proc, reply):
        with write_lock:
            proc.stdin.write(json.dumps(reply, ensure_ascii=False) + "\n")
            proc.stdin.flush()

    def heartbeat(proc, stopped):
        while not stopped.is_set():
            try:
                send(proc, {"heartbeat": True})
            except (OSError, ValueError):
                break
            stopped.wait(3)

    def process(job, proc):
        job_id = job.get("id", "")
        reply = {"id": job_id, "result": None}
        try:
            if (
                not isinstance(job_id, str)
                or not re.fullmatch(r"[0-9a-f]{32}", job_id)
                or job.get("name") not in NAMES
                or job.get("model") != model
                or type(job.get("max_tokens")) is not int
                or not 1 <= job["max_tokens"] <= 1024
                or not isinstance(job.get("payload"), dict)
                or not isinstance(job.get("schema"), dict)
                or not isinstance(job.get("system"), str)
                or not isinstance(job["payload"].get("query"), str)
                or len(job["payload"]["query"]) > 200
            ):
                print("Search relay rejected job metadata", flush=True)
                return
            timeout = min(float(job["timeout"]), float(job["expires_at"]) - time.time(), 5)
            if timeout < 0.5:
                print("Search relay job expired before inference", flush=True)
                return
            result, _ = request_structured_json(
                (key, model, url, provider, fmt, timeout),
                job["payload"],
                job["system"],
                lambda value: value if isinstance(value, dict) else None,
                job["schema"],
                max_tokens=job["max_tokens"],
                context_size=1024,
                schema_name=job["name"],
                connect_timeout=min(2, timeout),
                paid_search=not model.endswith(":free"),
            )
            reply["result"] = result
            print("Search request completed", flush=True)
        except AdjudicationUnavailable as error:
            print("Search inference unavailable:", str(error), flush=True)
        except Exception:
            # No query, provider response, or credential is written to logs.
            print("Search inference unavailable", flush=True)
        finally:
            try:
                send(proc, reply)
            except (OSError, ValueError):
                pass
            slots.release()

    with ThreadPoolExecutor(max_workers=2) as pool:
        while True:
            try:
                with subprocess.Popen(
                    cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8"
                ) as proc:
                    stopped = threading.Event()
                    pulse = None
                    try:
                        for line in proc.stdout:
                            if len(line.encode()) > MAX_BYTES:
                                continue
                            try:
                                job = json.loads(line)
                            except ValueError:
                                continue
                            if not isinstance(job, dict):
                                continue
                            if job.get("ready") is True:
                                print("Private search worker connected", flush=True)
                                if pulse is None:
                                    pulse = threading.Thread(
                                        target=heartbeat, args=(proc, stopped), daemon=True
                                    )
                                    pulse.start()
                                continue
                            if slots.acquire(blocking=False):
                                pool.submit(process, job, proc)
                            else:
                                print("Search relay busy", flush=True)
                                send(proc, {"id": job.get("id", ""), "result": None})
                    finally:
                        stopped.set()
                        if pulse:
                            pulse.join(timeout=1)
            except OSError:
                print("Search worker connection unavailable", flush=True)
            time.sleep(3)


if __name__ == "__main__":
    main()
