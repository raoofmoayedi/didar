import json
import re
import sqlite3
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from catalog.backups import create_sqlite_backup


class Command(BaseCommand):
    help = (
        "Back up local SQLite under data/backups and verify an isolated restore. Never overwrite."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--name", help="New filename ending in .sqlite3; directories are forbidden."
        )

    def handle(self, *args, **options):
        database = settings.DATABASES["default"]
        if database["ENGINE"] != "django.db.backends.sqlite3":
            raise CommandError(
                "This command supports SQLite only; use native PostgreSQL backup tools."
            )
        source = str(database["NAME"])
        if source == ":memory:" or source.startswith("file:"):
            raise CommandError("Backup requires a file-backed SQLite database.")
        name = options["name"] or timezone.now().strftime("database-%Y%m%dT%H%M%S%fZ.sqlite3")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.sqlite3", name):
            raise CommandError(
                "Use a filename such as backup-20260917.sqlite3, without any directory."
            )
        data_dir = Path(settings.DATA_DIR).resolve()
        backup_dir = data_dir / "backups"
        if backup_dir.resolve().parent != data_dir or backup_dir.is_symlink():
            raise CommandError("The backup directory must stay directly inside DATA_DIR.")
        try:
            backup_dir.mkdir(exist_ok=True)
            report = create_sqlite_backup(source, backup_dir / name)
        except (OSError, ValueError, sqlite3.Error) as error:
            raise CommandError(f"Backup failed: {error}") from error
        self.stdout.write(json.dumps(report, ensure_ascii=True, indent=2))
