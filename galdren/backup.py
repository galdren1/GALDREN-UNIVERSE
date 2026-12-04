"""Consistent SQLite backup helper using SQLite's Online Backup API."""

from __future__ import annotations

import os
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Iterator
from urllib.parse import quote


def _integrity_check(path: Path) -> None:
    uri = f"file:{quote(path.as_posix(), safe='/:')}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        result = db.execute("PRAGMA integrity_check").fetchone()
    if not result or result[0] != "ok":
        raise sqlite3.DatabaseError("SQLite backup failed integrity_check")


def backup_database(source: str | Path, destination: str | Path) -> Path:
    """Write and verify a snapshot without interrupting active database users."""
    source_path = Path(source).resolve()
    destination_path = Path(destination).resolve()
    if not source_path.is_file():
        raise FileNotFoundError("SQLite source database does not exist")
    if source_path == destination_path:
        raise ValueError("Backup destination must differ from its source")
    if destination_path.exists():
        raise FileExistsError("Refusing to overwrite an existing backup")
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{destination_path.name}.", suffix=".tmp", dir=destination_path.parent
    )
    os.close(fd)
    temporary_path = Path(temporary_name)
    try:
        with closing(sqlite3.connect(source_path, timeout=8)) as source_db:
            with closing(sqlite3.connect(temporary_path, timeout=8)) as backup_db:
                source_db.backup(backup_db, pages=128, sleep=0.05)
                backup_db.commit()
        _integrity_check(temporary_path)
        with temporary_path.open("r+b") as handle:
            os.fsync(handle.fileno())
        os.replace(temporary_path, destination_path)
        return destination_path
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise


@contextmanager
def temporary_database_backup(source: str | Path) -> Iterator[Path]:
    """Create a verified disposable database snapshot for isolated checks."""
    with tempfile.TemporaryDirectory(prefix="galdren-db-backup-") as temporary_dir:
        backup_path = Path(temporary_dir) / "orders-backup.sqlite3"
        backup_database(source, backup_path)
        yield backup_path
