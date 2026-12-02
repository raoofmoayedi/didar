"""Container process entry point; role selection never implicitly seeds demo data."""

import os
import subprocess
import sys
from ipaddress import ip_address


def main():
    args = sys.argv[1:] or ["web"]
    role = args[0]
    if role == "web":
        proxy = os.getenv("WAITRESS_TRUSTED_PROXY", "").strip()
        proxy_options = []
        if proxy:
            try:
                proxy = str(ip_address(proxy))
            except ValueError:
                raise SystemExit("WAITRESS_TRUSTED_PROXY must be a single IP address") from None
            proxy_options = [
                f"--trusted-proxy={proxy}",
                "--trusted-proxy-headers=x-forwarded-for x-forwarded-proto",
            ]
        subprocess.run([sys.executable, "manage.py", "migrate", "--noinput"], check=True)
        subprocess.run([sys.executable, "manage.py", "activate_live"], check=True)
        subprocess.run([sys.executable, "manage.py", "collectstatic", "--noinput"], check=True)
        command = [
            "waitress-serve",
            "--listen=0.0.0.0:8000",
            "--threads=4",
            *proxy_options,
            "config.wsgi:application",
        ]
    elif role == "worker":
        command = [
            "celery",
            "-A",
            "config.celery:app",
            "worker",
            "--loglevel=INFO",
            f"--concurrency={min(4, max(1, int(os.getenv('CELERY_WORKER_CONCURRENCY', '2'))))}",
            "--prefetch-multiplier=1",
        ]
    elif role == "beat":
        command = [
            "celery",
            "-A",
            "config.celery:app",
            "beat",
            "--loglevel=INFO",
            "--schedule=/app/data/celerybeat-schedule",
        ]
    else:
        command = args
    os.execvp(command[0], command)


if __name__ == "__main__":
    main()
