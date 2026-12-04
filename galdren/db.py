"""SQLite access and additive, versioned schema setup."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from galdren.backup import backup_database
from galdren.settings import Settings, load_settings


class DatabaseNotInitialized(RuntimeError):
    pass


TABLES: dict[str, dict[str, str]] = {
    "rate_limit_windows": {
        "key": "TEXT NOT NULL", "started_at": "INTEGER NOT NULL",
        "hits": "INTEGER NOT NULL",
    },
    "activity_log": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT", "user_id": "INTEGER",
        "kind": "TEXT", "detail": "TEXT", "created_at": "TEXT",
    },
    "chat_msgs": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT", "user_id": "INTEGER",
        "from_admin": "INTEGER DEFAULT 0", "text": "TEXT", "file": "TEXT",
        "read_admin": "INTEGER DEFAULT 0", "read_user": "INTEGER DEFAULT 0",
        "created_at": "TEXT",
    },
    "clicks": {"link": "TEXT PRIMARY KEY", "count": "INTEGER DEFAULT 0"},
    "lead_files": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT", "lead_id": "INTEGER",
        "fname": "TEXT", "created_at": "TEXT",
    },
    "leads": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT", "user_id": "INTEGER DEFAULT 0",
        "username": "TEXT", "name": "TEXT", "task": "TEXT", "budget": "TEXT",
        "status": "TEXT DEFAULT 'new'", "created_at": "TEXT",
        "service": "TEXT", "promo": "TEXT", "discount": "INTEGER DEFAULT 0",
        "order_id": "INTEGER", "reminded": "INTEGER DEFAULT 0",
        "budget_value": "REAL", "source": "TEXT", "admin_note": "TEXT", "contact": "TEXT",
    },
    "orders": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT", "client": "TEXT", "task": "TEXT",
        "price": "TEXT", "deadline": "TEXT", "status": "TEXT DEFAULT 'active'",
        "paid": "REAL DEFAULT 0", "created_at": "TEXT", "closed_at": "TEXT",
        "notified": "INTEGER DEFAULT 0", "lead_user": "INTEGER",
        "stage": "TEXT DEFAULT 'new'",
    },
    "projects": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT", "lead_id": "INTEGER",
        "title": "TEXT", "category": "TEXT", "status": "TEXT",
        "file_id": "TEXT", "created_at": "TEXT",
    },
    "promo_users": {
        "code": "TEXT", "user_id": "INTEGER", "status": "TEXT",
        "used_at": "TEXT",
    },
    "promos": {
        "code": "TEXT PRIMARY KEY", "percent": "INTEGER", "expires": "TEXT",
        "max_uses": "INTEGER", "used_count": "INTEGER DEFAULT 0",
        "created": "TEXT", "kind": "TEXT",
    },
    "reviews": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT", "order_id": "INTEGER",
        "user_id": "INTEGER", "name": "TEXT", "stars": "INTEGER",
        "rtext": "TEXT", "photo": "TEXT", "status": "TEXT DEFAULT 'draft'",
        "created": "TEXT", "pub_format": "TEXT", "work_consent": "INTEGER DEFAULT 0",
        "draft_msg": "TEXT", "work_id": "INTEGER", "rev_msg": "TEXT",
    },
    "settings": {"key": "TEXT PRIMARY KEY", "value": "TEXT"},
    "site_users": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT", "username": "TEXT UNIQUE",
        "pw_hash": "TEXT", "salt": "TEXT", "email": "TEXT", "avatar": "TEXT",
        "bio": "TEXT", "created_at": "TEXT", "banner": "TEXT",
        "role": "TEXT DEFAULT 'user'", "public_id": "TEXT",
        "banned": "INTEGER DEFAULT 0", "last_seen": "TEXT",
    },
    "ticket_msgs": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT", "ticket_id": "INTEGER",
        "from_admin": "INTEGER DEFAULT 0", "text": "TEXT", "file": "TEXT",
        "created_at": "TEXT",
    },
    "tickets": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT", "user_id": "INTEGER",
        "category": "TEXT", "subject": "TEXT", "status": "TEXT DEFAULT 'open'",
        "created_at": "TEXT", "updated_at": "TEXT",
    },
    "users": {
        "user_id": "INTEGER PRIMARY KEY", "name": "TEXT", "username": "TEXT",
        "joined": "TEXT", "marketing_opt_in": "INTEGER NOT NULL DEFAULT 0",
        "marketing_opt_in_at": "TEXT", "marketing_opt_out_at": "TEXT",
    },
    "promo_broadcasts": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT", "code": "TEXT NOT NULL",
        "audience": "TEXT NOT NULL", "requested_by": "INTEGER NOT NULL",
        "status": "TEXT NOT NULL DEFAULT 'pending'", "created_at": "TEXT NOT NULL",
        "finished_at": "TEXT", "sent": "INTEGER DEFAULT 0",
        "failed": "INTEGER DEFAULT 0", "skipped": "INTEGER DEFAULT 0",
    },
    "password_reset_codes": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT", "user_id": "INTEGER NOT NULL",
        "token_hash": "TEXT NOT NULL", "created_at": "TEXT NOT NULL",
        "expires_at": "TEXT NOT NULL", "attempts": "INTEGER NOT NULL DEFAULT 0",
        "used_at": "TEXT",
    },
    "works": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT", "file_id": "TEXT",
        "caption": "TEXT", "channel_msg": "TEXT", "created": "TEXT",
        "category": "TEXT", "status": "TEXT DEFAULT 'published'", "local_file": "TEXT",
    },
}


def connect(path: str | Path | None = None, *, settings: Settings | None = None) -> sqlite3.Connection:
    target = Path(path) if path is not None else (settings or load_settings()).database_path
    if not target.is_file():
        raise DatabaseNotInitialized(
            f"Database is missing at {target}. Run `python -m galdren.cli init-db` first."
        )
    connection = sqlite3.connect(target, timeout=8, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 8000")
    return connection


@contextmanager
def transaction(connection: sqlite3.Connection, *, immediate: bool = True) -> Iterator[sqlite3.Connection]:
    connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        yield connection
    except Exception:
        connection.rollback()
        raise
    else:
        connection.commit()


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in connection.execute(f'PRAGMA table_info("{table}")')}


def migrate_database(
    path: str | Path | None = None,
    *,
    settings: Settings | None = None,
    backup_dir: str | Path | None = None,
) -> Path | None:
    """Apply additive v1 compatibility schema after making a verified backup."""
    cfg = settings or load_settings()
    target = Path(path) if path is not None else cfg.database_path
    target = target.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    had_data = target.exists() and target.stat().st_size > 0
    backup_path: Path | None = None
    if had_data:
        probe = sqlite3.connect(target)
        try:
            existing = probe.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' LIMIT 1"
            ).fetchone()
        finally:
            probe.close()
        if existing:
            directory = Path(backup_dir) if backup_dir else cfg.backup_dir
            directory.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            backup_path = directory / f"{target.stem}-before-v2-migration-{stamp}.sqlite3"
            backup_database(target, backup_path)
    connection = sqlite3.connect(target, timeout=8, isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA busy_timeout = 8000")
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        for table, definitions in TABLES.items():
            columns_sql = ", ".join(f'"{name}" {definition}' for name, definition in definitions.items())
            connection.execute(f'CREATE TABLE IF NOT EXISTS "{table}" ({columns_sql})')
            current = _columns(connection, table)
            for name, definition in definitions.items():
                if name not in current:
                    # SQLite cannot add a primary-key or unique column with ALTER.
                    if "PRIMARY KEY" in definition or "UNIQUE" in definition:
                        raise RuntimeError(f"Cannot safely add key column {table}.{name}; manual review required")
                    connection.execute(f'ALTER TABLE "{table}" ADD COLUMN "{name}" {definition}')
        connection.execute("CREATE INDEX IF NOT EXISTS idx_leads_status_created ON leads(status, created_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_orders_status_created ON orders(status, created_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_reviews_status_created ON reviews(status, created)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_promo_users_code_user ON promo_users(code, user_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_users_marketing_opt_in ON users(marketing_opt_in, user_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_promo_broadcast_status_created ON promo_broadcasts(status, created_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_password_reset_user_created ON password_reset_codes(user_id, created_at)")
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
            (1, datetime.now(timezone.utc).isoformat()),
        )
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
            (2, datetime.now(timezone.utc).isoformat()),
        )
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
            (3, datetime.now(timezone.utc).isoformat()),
        )
        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_rate_limit_key_window ON rate_limit_windows(key, started_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_rate_limit_started ON rate_limit_windows(started_at)")
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
            (4, datetime.now(timezone.utc).isoformat()),
        )
        check = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            raise sqlite3.DatabaseError("Database integrity check failed after migration")
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    return backup_path


@contextmanager
def database_session(path: str | Path | None = None, *, settings: Settings | None = None) -> Iterator[sqlite3.Connection]:
    connection = connect(path, settings=settings)
    try:
        yield connection
    finally:
        connection.close()
