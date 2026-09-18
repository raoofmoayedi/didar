"""Consistent SQLite snapshots with a restore check, without replacing the live DB."""

import hashlib
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path


def _copy_database(source, target):
    deadline = time.monotonic() + 120

    def progress(status, remaining, total):
        if time.monotonic() > deadline:
            raise TimeoutError("SQLite backup exceeded its 120 second limit")

    source.backup(target, pages=256, progress=progress, sleep=0.05)


def _verified_contents(connection):
    if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("SQLite integrity check failed")
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("SQLite foreign-key check failed")
    schema = connection.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
    ).fetchall()
    counts = {}
    for kind, name, _, _ in schema:
        if kind == "table":
            quoted = '"' + name.replace('"', '""') + '"'
            counts[name] = connection.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0]
    return schema, counts


def create_sqlite_backup(source_path, output_path):
    """Use SQLite's online backup API, then restore the result to an isolated file.

    The destination is exclusively created, including for symlinks. An existing
    file or the source path is never overwritten. Caller chooses the directory.
    """
    source_path = Path(source_path).resolve(strict=True)
    output_path = Path(output_path).absolute()
    if not source_path.is_file():
        raise ValueError("The source database must be an existing file")
    if output_path.resolve() == source_path:
        raise ValueError("The backup must not replace the source database")
    # Reserve before opening SQLite, which otherwise silently opens existing files.
    with output_path.open("xb"):
        pass
    try:
        with closing(sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(output_path)) as backup:
                _copy_database(source, backup)
                schema, counts = _verified_contents(backup)
                with tempfile.TemporaryDirectory(
                    prefix=".restore-check-", dir=output_path.parent
                ) as temporary:
                    restored_path = Path(temporary) / "restored.sqlite3"
                    with closing(sqlite3.connect(restored_path)) as restored:
                        _copy_database(backup, restored)
                        restored_schema, restored_counts = _verified_contents(restored)
                    if (restored_schema, restored_counts) != (schema, counts):
                        raise ValueError("Restored SQLite schema or row counts differ from backup")
        with output_path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        return {
            "path": str(output_path),
            "bytes": output_path.stat().st_size,
            "sha256": digest,
            "tables": counts,
            "integrity_verified": True,
            "restore_verified": True,
        }
    except Exception:
        output_path.unlink(missing_ok=True)
        raise
