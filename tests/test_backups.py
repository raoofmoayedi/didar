import json
import sqlite3
from contextlib import closing
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from catalog.backups import create_sqlite_backup


@pytest.fixture
def sqlite_file(tmp_path):
    path = tmp_path / "original.sqlite3"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE item (id INTEGER PRIMARY KEY, title TEXT, price INTEGER)")
        connection.execute("INSERT INTO item VALUES (1, 'ساعت کامل', 1234567)")
        connection.commit()
    return path


def test_backup_preserves_content_and_source_and_verifies_restore(sqlite_file, tmp_path):
    original = sqlite_file.read_bytes()
    backup = tmp_path / "backup.sqlite3"
    report = create_sqlite_backup(sqlite_file, backup)
    assert report["integrity_verified"] and report["restore_verified"]
    assert report["tables"] == {"item": 1}
    assert report["bytes"] > 0 and len(report["sha256"]) == 64
    assert sqlite_file.read_bytes() == original
    with closing(sqlite3.connect(backup)) as restored:
        assert restored.execute("SELECT * FROM item").fetchall() == [(1, "ساعت کامل", 1234567)]
    assert not list(tmp_path.glob(".restore-check-*"))


def test_backup_includes_committed_wal_content(sqlite_file, tmp_path):
    with closing(sqlite3.connect(sqlite_file)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("INSERT INTO item VALUES (2, 'Second', 456)")
        writer.commit()
        output = tmp_path / "with-wal.sqlite3"
        assert create_sqlite_backup(sqlite_file, output)["tables"]["item"] == 2
        with closing(sqlite3.connect(output)) as restored:
            assert restored.execute("SELECT price FROM item WHERE id = 2").fetchone() == (456,)


def test_existing_output_and_original_are_never_overwritten(sqlite_file, tmp_path):
    before = sqlite_file.read_bytes()
    with pytest.raises(ValueError, match="replace"):
        create_sqlite_backup(sqlite_file, sqlite_file)
    output = tmp_path / "existing.sqlite3"
    output.write_bytes(b"existing content")
    with pytest.raises(FileExistsError):
        create_sqlite_backup(sqlite_file, output)
    assert output.read_bytes() == b"existing content"
    assert sqlite_file.read_bytes() == before


def test_failed_restore_is_not_published_as_a_valid_backup(sqlite_file, tmp_path):
    from catalog.backups import _verified_contents

    output = tmp_path / "bad.sqlite3"
    with patch(
        "catalog.backups._verified_contents", side_effect=[([], {}), ValueError("restore failed")]
    ):
        with pytest.raises(ValueError, match="restore failed"):
            create_sqlite_backup(sqlite_file, output)
    assert not output.exists()
    assert sqlite_file.exists() and not list(tmp_path.glob(".restore-check-*"))
    with closing(sqlite3.connect(sqlite_file)) as connection:
        assert _verified_contents(connection)[1] == {"item": 1}


def test_command_confines_output_and_rejects_existing_name(sqlite_file, tmp_path, settings):
    settings.DATA_DIR = tmp_path
    settings.DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": sqlite_file}}
    stdout = StringIO()
    call_command("backup_database", name="verified.sqlite3", stdout=stdout)
    report = json.loads(stdout.getvalue())
    assert report["path"] == str(tmp_path / "backups" / "verified.sqlite3")
    assert report["restore_verified"]
    with pytest.raises(CommandError, match="Backup failed"):
        call_command("backup_database", name="verified.sqlite3", stdout=StringIO())
    for name in ("../outside.sqlite3", r"..\outside.sqlite3", "C:/outside.sqlite3", "backup.txt"):
        with pytest.raises(CommandError, match="filename"):
            call_command("backup_database", name=name, stdout=StringIO())
    assert not (tmp_path / "outside.sqlite3").exists()


def test_command_rejects_unsupported_database_without_creating_files(tmp_path, settings):
    settings.DATA_DIR = tmp_path
    settings.DATABASES = {"default": {"ENGINE": "django.db.backends.postgresql", "NAME": "prod"}}
    with pytest.raises(CommandError, match="SQLite only"):
        call_command("backup_database", stdout=StringIO())
    settings.DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
    with pytest.raises(CommandError, match="file-backed"):
        call_command("backup_database", stdout=StringIO())
    assert not (tmp_path / "backups").exists()
