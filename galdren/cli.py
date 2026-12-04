"""Explicit database and first-owner setup commands."""

from __future__ import annotations

import argparse
import getpass
import sqlite3
from pathlib import Path

from galdren.db import TABLES, migrate_database
from galdren.security import hash_password, now_iso


def _database_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--database", required=True, help="Explicit path to the target SQLite file")


def _init_database(args) -> int:
    target = Path(args.database).expanduser().resolve()
    backup = migrate_database(target, backup_dir=args.backup_dir)
    print("Schema initialized or upgraded with additive changes.")
    if backup:
        print(f"Verified pre-migration backup: {backup}")
    return 0


def _check_database(args) -> int:
    target = Path(args.database).expanduser().resolve()
    if not target.is_file():
        print("Database file not found.")
        return 2
    connection = sqlite3.connect(f"file:{target.as_posix()}?mode=ro", uri=True)
    try:
        result = connection.execute("PRAGMA integrity_check").fetchone()[0]
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        connection.close()
    print(f"integrity_check: {result}")
    expected = set(TABLES) | {"schema_migrations"}
    missing = expected - tables
    print(f"expected tables present: {len(expected - missing)}/{len(expected)}")
    return 0 if result == "ok" and not missing else 1


def _backup_database(args) -> int:
    from galdren.backup import backup_database
    target = Path(args.database).expanduser().resolve()
    destination = Path(args.destination).expanduser().resolve()
    path = backup_database(target, destination)
    print(f"Verified backup created: {path}")
    return 0


def _create_admin(args) -> int:
    target = Path(args.database).expanduser().resolve()
    if not target.is_file():
        print("Database file not found. Run init-db first.")
        return 2
    connection = sqlite3.connect(target, timeout=8)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN IMMEDIATE")
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='site_users'").fetchone() is None:
            print("site_users table not found. Run init-db first.")
            connection.rollback()
            return 2
        if connection.execute("SELECT 1 FROM site_users WHERE role='admin' LIMIT 1").fetchone():
            print("An administrator already exists; refusing to replace or add another through bootstrap.")
            connection.rollback()
            return 3
        username = args.username.strip()
        if not 3 <= len(username) <= 32 or not username.replace("_", "").isalnum():
            print("Username must be 3–32 letters, digits or underscores.")
            connection.rollback()
            return 2
        user = connection.execute("SELECT id, username FROM site_users WHERE username = ? COLLATE NOCASE", (username,)).fetchone()
        if user:
            if args.authorize_existing != user["username"]:
                print("Existing account promotion requires --authorize-existing with the exact account name.")
                connection.rollback()
                return 3
            user_id = user["id"]
        else:
            if args.authorize_existing:
                print("The named account does not exist.")
                connection.rollback()
                return 3
            first = getpass.getpass("New administrator password (10+ characters): ")
            second = getpass.getpass("Repeat password: ")
            if first != second or len(first) < 10:
                print("Passwords did not match or were too short.")
                connection.rollback()
                return 2
            password_hash, salt = hash_password(first)
            cursor = connection.execute(
                "INSERT INTO site_users(username, pw_hash, salt, created_at, role, banned) VALUES (?, ?, ?, ?, 'admin', 0)",
                (username, password_hash, salt, now_iso()),
            )
            user_id = cursor.lastrowid
        connection.execute("UPDATE site_users SET role='admin', banned=0 WHERE id=?", (user_id,))
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    print(f"Administrator access configured for account {username}.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="galdren")
    subparsers = parser.add_subparsers(dest="command", required=True)
    init_parser = subparsers.add_parser("init-db", help="Create or additively upgrade the selected database")
    _database_argument(init_parser)
    init_parser.add_argument("--backup-dir", help="Directory for the verified pre-migration backup")
    init_parser.set_defaults(handler=_init_database)
    check_parser = subparsers.add_parser("check-db", help="Check SQLite integrity and table presence")
    _database_argument(check_parser)
    check_parser.set_defaults(handler=_check_database)
    backup_parser = subparsers.add_parser("backup-db", help="Create a verified Online Backup API snapshot")
    _database_argument(backup_parser)
    backup_parser.add_argument("--destination", required=True)
    backup_parser.set_defaults(handler=_backup_database)
    admin_parser = subparsers.add_parser("create-admin", help="Bootstrap the first website administrator")
    _database_argument(admin_parser)
    admin_parser.add_argument("username")
    admin_parser.add_argument("--authorize-existing", help="Exact username to authorize for first-admin promotion")
    admin_parser.set_defaults(handler=_create_admin)
    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
