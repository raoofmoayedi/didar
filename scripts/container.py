"""Container process entry point; role selection never implicitly seeds demo data."""

import os
import subprocess
import sys


def main():
    args = sys.argv[1:] or ["web"]
    role = args[0]
    if role == "web":
        subprocess.run([sys.executable, "manage.py", "migrate", "--noinput"], check=True)
        subprocess.run([sys.executable, "manage.py", "activate_live"], check=True)
        subprocess.run([sys.executable, "manage.py", "collectstatic", "--noinput"], check=True)
        command = [
            "waitress-serve",
            "--listen=0.0.0.0:8000",
            "--threads=4",
            "config.wsgi:application",
        ]
    elif role == "worker":
        command = [
            "celery",
            "-A",
            "config.celery:app",
            "worker",
            "--loglevel=INFO",
            "--concurrency=2",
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
