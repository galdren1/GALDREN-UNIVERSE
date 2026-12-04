"""Authentication, authorization and request protection helpers."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timezone

from flask import abort, current_app, g, request, session

NEW_PBKDF2_ROUNDS = 600_000
LEGACY_PBKDF2_ROUNDS = 200_000


def hash_password(password: str) -> tuple[str, str]:
    salt = secrets.token_hex(24)
    encoded_salt = f"pbkdf2_sha256${NEW_PBKDF2_ROUNDS}${salt}"
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), NEW_PBKDF2_ROUNDS)
    return digest.hex(), encoded_salt


def verify_password(password: str, stored_hash: str, stored_salt: str) -> bool:
    if not stored_hash or not stored_salt:
        return False
    try:
        if stored_salt.startswith("pbkdf2_sha256$"):
            _, rounds, salt = stored_salt.split("$", 2)
            iterations = int(rounds)
        else:
            salt = stored_salt
            iterations = LEGACY_PBKDF2_ROUNDS
        if iterations < 100_000 or iterations > 2_000_000:
            return False
        candidate = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), salt.encode(), iterations
        ).hex()
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(candidate, stored_hash)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def current_user():
    user_id = session.get("user_id")
    if not user_id:
        return None
    row = g.db.execute(
        "SELECT id, username, email, avatar, bio, created_at, banner, role, public_id, banned, last_seen, salt "
        "FROM site_users WHERE id = ?",
        (user_id,),
    ).fetchone()
    auth_version = session.get("auth_version", "")
    if (
        row is None
        or row["banned"]
        or not auth_version
        or not hmac.compare_digest(str(auth_version), str(row["salt"] or ""))
    ):
        session.clear()
        return None
    return row


def is_admin(user=None) -> bool:
    user = user if user is not None else current_user()
    return bool(user and user["role"] == "admin")


def require_login(view):
    from functools import wraps

    @wraps(view)
    def wrapped(*args, **kwargs):
        if current_user() is None:
            abort(401)
        return view(*args, **kwargs)

    return wrapped


def require_admin(view):
    from functools import wraps

    @wraps(view)
    def wrapped(*args, **kwargs):
        if not is_admin():
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def csrf_token() -> str:
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


def verify_csrf() -> None:
    supplied = request.form.get("csrf_token", "") or request.headers.get("X-CSRF-Token", "")
    expected = session.get("csrf_token", "")
    if request.method == "POST" and (not supplied or not expected or not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))):
        abort(400, description="Форма устарела. Обновите страницу и повторите отправку.")


def rate_limit(key: str, *, limit: int, window_seconds: int) -> bool:
    """Enforce a shared fixed-window limit across all web workers."""
    now = int(datetime.now(timezone.utc).timestamp())
    start = now - now % window_seconds
    digest = hmac.new(current_app.secret_key.encode(), key.encode(), hashlib.sha256).hexdigest()
    g.db.execute("DELETE FROM rate_limit_windows WHERE started_at < ?", (now - 86_400,))
    cursor = g.db.execute(
        "INSERT INTO rate_limit_windows(key, started_at, hits) VALUES (?, ?, 1) "
        "ON CONFLICT(key, started_at) DO UPDATE SET hits = hits + 1 WHERE hits < ?",
        (digest, start, limit),
    )
    return cursor.rowcount == 1
