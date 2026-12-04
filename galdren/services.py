"""Business operations shared by the website and Telegram bot."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from galdren.db import transaction
from galdren.security import hash_password, now_iso, verify_password


def create_site_user(connection: sqlite3.Connection, *, username: str, password: str, email: str = "") -> int:
    normalized = username.strip()
    if not 3 <= len(normalized) <= 32 or not normalized.replace("_", "").isalnum():
        raise ValueError("Логин должен содержать 3–32 буквы, цифры или подчёркивания.")
    if len(password) < 10 or len(password) > 256:
        raise ValueError("Пароль должен содержать от 10 до 256 символов.")
    password_hash, salt = hash_password(password)
    with transaction(connection):
        if connection.execute(
            "SELECT 1 FROM site_users WHERE username = ? COLLATE NOCASE", (normalized,)
        ).fetchone():
            raise ValueError("Этот логин уже занят.")
        cursor = connection.execute(
            "INSERT INTO site_users(username, pw_hash, salt, email, created_at, role, banned) "
            "VALUES (?, ?, ?, ?, ?, 'user', 0)",
            (normalized, password_hash, salt, email.strip()[:254], now_iso()),
        )
    return int(cursor.lastrowid)


def authenticate_site_user(connection: sqlite3.Connection, username: str, password: str):
    if not 3 <= len(username.strip()) <= 32 or not 1 <= len(password) <= 256:
        return None
    user = connection.execute(
        "SELECT id, username, pw_hash, salt, role, banned FROM site_users WHERE username = ? COLLATE NOCASE",
        (username.strip(),),
    ).fetchone()
    if not user or user["banned"] or not verify_password(password, user["pw_hash"], user["salt"]):
        return None
    if user["salt"].startswith("pbkdf2_sha256$"):
        return user
    # Upgrade legacy hashes after successful verification while keeping the row compatible.
    new_hash, new_salt = hash_password(password)
    updated = connection.execute(
        "UPDATE site_users SET pw_hash = ?, salt = ? WHERE id = ? AND salt = ? AND pw_hash = ? AND banned = 0",
        (new_hash, new_salt, user["id"], user["salt"], user["pw_hash"]),
    )
    return {**dict(user), "salt": new_salt} if updated.rowcount else None


def create_lead(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    username: str = "",
    name: str,
    task: str,
    budget: str = "",
    budget_value: float | None = None,
    service: str = "",
    source: str = "website",
    promo: str = "",
    discount: int = 0,
    contact: str = "",
) -> int:
    if source not in {"website", "telegram"}:
        raise ValueError("Недопустимый источник заявки.")
    if not name.strip() or not task.strip():
        raise ValueError("Укажите имя и описание задачи.")
    if len(name) > 120 or len(task) > 4000 or len(contact) > 254:
        raise ValueError("Проверьте длину полей формы.")
    normalized_promo = promo.strip().upper()
    actual_discount = max(0, min(discount, 100))
    with transaction(connection):
        if normalized_promo:
            valid, actual_discount, promo_message = validate_promo(connection, normalized_promo, user_id)
            if not valid:
                raise ValueError(promo_message)
            connection.execute(
                "UPDATE promos SET used_count = used_count + 1 WHERE upper(code) = ?",
                (normalized_promo,),
            )
            connection.execute(
                "INSERT INTO promo_users(code, user_id, status, used_at) VALUES (?, ?, 'used', ?)",
                (normalized_promo, user_id, now_iso()),
            )
        cursor = connection.execute(
            "INSERT INTO leads(user_id, username, name, task, budget, status, created_at, service, promo, "
            "discount, budget_value, source, contact) VALUES (?, ?, ?, ?, ?, 'new', ?, ?, ?, ?, ?, ?, ?)",
            (user_id, username[:64], name.strip(), task.strip(), budget[:120], now_iso(), service[:120],
             normalized_promo[:64], actual_discount, budget_value, source, contact.strip()),
        )
        connection.execute(
            "INSERT INTO activity_log(user_id, kind, detail, created_at) VALUES (?, 'lead_created', ?, ?)",
            (user_id, f"lead:{cursor.lastrowid}", now_iso()),
        )
    return int(cursor.lastrowid)


def update_lead_status(connection: sqlite3.Connection, lead_id: int, status: str, *, note: str | None = None) -> None:
    allowed = {"new", "accepted", "rejected", "in_progress", "closed", "archived"}
    if status not in allowed:
        raise ValueError("Недопустимый статус заявки.")
    with transaction(connection):
        lead = connection.execute("SELECT id, admin_note FROM leads WHERE id = ?", (lead_id,)).fetchone()
        if lead is None:
            raise LookupError("Заявка не найдена.")
        if note is None:
            connection.execute("UPDATE leads SET status = ? WHERE id = ?", (status, lead_id))
        else:
            connection.execute(
                "UPDATE leads SET status = ?, admin_note = ? WHERE id = ?",
                (status, note[:4000], lead_id),
            )
        connection.execute(
            "INSERT INTO activity_log(user_id, kind, detail, created_at) VALUES (0, 'lead_status', ?, ?)",
            (f"lead:{lead_id}:{status}", now_iso()),
        )


def create_order_from_lead(connection: sqlite3.Connection, lead_id: int, *, note: str | None = None) -> int:
    with transaction(connection):
        lead = connection.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
        if lead is None:
            raise LookupError("Заявка не найдена.")
        if lead["order_id"]:
            if note is not None:
                connection.execute("UPDATE leads SET admin_note = ? WHERE id = ?", (note, lead_id))
            return int(lead["order_id"])
        if (lead["status"] or "").casefold() in {"rejected", "archived", "closed"}:
            raise ValueError("Закрытую или отклонённую заявку нельзя принять")
        source_user_id = int(lead["user_id"] or 0)
        linked_telegram_user = source_user_id if lead["source"] in {"telegram", "bot"} and source_user_id > 0 else None
        cursor = connection.execute(
            "INSERT INTO orders(client, task, price, deadline, status, paid, created_at, lead_user, stage) "
            "VALUES (?, ?, ?, '', 'active', 0, ?, ?, 'new')",
            (lead["name"] or lead["username"] or "Клиент", lead["task"], lead["budget"] or "По договорённости",
             now_iso(), linked_telegram_user),
        )
        order_id = int(cursor.lastrowid)
        connection.execute(
            "UPDATE leads SET status = 'accepted', order_id = ?, admin_note = coalesce(?, admin_note) WHERE id = ?",
            (order_id, note, lead_id),
        )
        connection.execute(
            "INSERT INTO activity_log(user_id, kind, detail, created_at) VALUES (?, 'order_created', ?, ?)",
            (lead["user_id"], f"order:{order_id}:lead:{lead_id}", now_iso()),
        )
        return order_id


def validate_promo(connection: sqlite3.Connection, code: str, user_id: int) -> tuple[bool, int, str]:
    normalized = code.strip().upper()
    promo = connection.execute("SELECT * FROM promos WHERE upper(code) = ?", (normalized,)).fetchone()
    if not promo:
        return False, 0, "Промокод не найден."
    if promo["expires"]:
        try:
            expires = datetime.fromisoformat(promo["expires"])
        except ValueError:
            return False, 0, "Промокод настроен некорректно."
        now = datetime.now(timezone.utc)
        if "T" not in promo["expires"] and " " not in promo["expires"]:
            if expires.date() < now.date():
                return False, 0, "Срок действия промокода закончился."
        elif expires.replace(tzinfo=expires.tzinfo or timezone.utc) < now:
            return False, 0, "Срок действия промокода закончился."
    if promo["max_uses"] is not None and promo["used_count"] >= promo["max_uses"]:
        return False, 0, "Лимит использований промокода исчерпан."
    if connection.execute(
        "SELECT 1 FROM promo_users WHERE upper(code) = ? AND user_id = ? AND status = 'used'",
        (normalized, user_id),
    ).fetchone():
        return False, 0, "Этот промокод уже использован."
    return True, max(0, min(int(promo["percent"] or 0), 100)), "Промокод применён."
