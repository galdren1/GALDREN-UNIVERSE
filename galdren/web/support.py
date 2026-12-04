"""Authenticated support tickets and direct message API."""

from __future__ import annotations

from pathlib import Path

from flask import Blueprint, abort, current_app, g, jsonify, redirect, render_template, request, send_from_directory, url_for

from galdren.security import current_user, is_admin, now_iso, rate_limit, require_login
from galdren.uploads import save_image

support = Blueprint("support", __name__)


@support.get("/support")
def support_home():
    user = current_user()
    if user is None:
        return render_template("support_public.html")
    if is_admin(user):
        rows = g.db.execute("SELECT * FROM tickets ORDER BY updated_at DESC LIMIT 200")
    else:
        rows = g.db.execute("SELECT * FROM tickets WHERE user_id = ? ORDER BY updated_at DESC", (user["id"],))
    return render_template("support.html", tickets=[dict(row) for row in rows], error=None)


@support.route("/support/new", methods=["GET", "POST"])
@require_login
def support_new():
    if request.method in {"GET", "HEAD"}:
        return render_template("support_new.html", error=None)
    user = current_user()
    if not rate_limit(f"ticket:{user['id']}", limit=5, window_seconds=3600):
        return render_template("support_new.html", error="Слишком много обращений. Попробуйте позже."), 429
    subject = request.form.get("subject", "").strip()
    category = request.form.get("category", "other").strip()[:64]
    text = request.form.get("text", "").strip()
    uploaded = request.files.get("file")
    if not subject or (not text and not (uploaded and uploaded.filename)) or len(subject) > 160 or len(text) > 4000:
        return render_template("support_new.html", error="Заполните тему и сообщение или приложите изображение."), 400
    file_name = None
    if uploaded and uploaded.filename:
        try:
            file_name = Path(save_image(uploaded, current_app.extensions["galdren_settings"].upload_dir, area="private/tickets")).name
        except ValueError as exc:
            return render_template("support_new.html", error=str(exc)), 400
    now = now_iso()
    cursor = g.db.execute(
        "INSERT INTO tickets(user_id, category, subject, status, created_at, updated_at) VALUES (?, ?, ?, 'open', ?, ?)",
        (user["id"], category, subject, now, now),
    )
    ticket_id = int(cursor.lastrowid)
    g.db.execute(
        "INSERT INTO ticket_msgs(ticket_id, from_admin, text, file, created_at) VALUES (?, 0, ?, ?, ?)",
        (ticket_id, text or None, file_name, now),
    )
    return redirect(url_for("support.ticket", ticket_id=ticket_id))


@support.route("/support/ticket/<int:ticket_id>", methods=["GET", "POST"])
@require_login
def ticket(ticket_id: int):
    user = current_user()
    row = g.db.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
    if not row or (row["user_id"] != user["id"] and not is_admin(user)):
        abort(404)
    if request.method == "POST":
        if not rate_limit(f"ticket-reply:{user['id']}", limit=30, window_seconds=3600):
            abort(429, description="Слишком много сообщений. Попробуйте позже.")
        text = request.form.get("text", "").strip()
        uploaded = request.files.get("file")
        if (not text and not (uploaded and uploaded.filename)) or len(text) > 4000:
            abort(400, description="Введите сообщение или приложите изображение.")
        file_name = None
        if uploaded and uploaded.filename:
            try:
                file_name = Path(save_image(uploaded, current_app.extensions["galdren_settings"].upload_dir, area="private/tickets")).name
            except ValueError as exc:
                abort(400, description=str(exc))
        g.db.execute(
            "INSERT INTO ticket_msgs(ticket_id, from_admin, text, file, created_at) VALUES (?, ?, ?, ?, ?)",
            (ticket_id, int(is_admin(user)), text or None, file_name, now_iso()),
        )
        g.db.execute("UPDATE tickets SET updated_at = ?, status = CASE WHEN ? = 1 THEN status ELSE 'open' END WHERE id = ?", (now_iso(), int(is_admin(user)), ticket_id))
        return redirect(url_for("support.ticket", ticket_id=ticket_id))
    messages = [dict(message) for message in g.db.execute(
        "SELECT id, from_admin, text, file, created_at FROM ticket_msgs WHERE ticket_id = ? ORDER BY id",
        (ticket_id,),
    )]
    for message in messages:
        if message["file"]:
            message["file_url"] = url_for("support.ticket_file", filename=message["file"])
    return render_template("ticket.html", ticket=dict(row), messages=messages)


@support.get("/support/file/<path:filename>")
@require_login
def ticket_file(filename: str):
    if Path(filename).name != filename:
        abort(404)
    user = current_user()
    query = (
        "SELECT 1 FROM ticket_msgs m JOIN tickets t ON t.id=m.ticket_id WHERE m.file=?"
        + ("" if is_admin(user) else " AND t.user_id=?")
    )
    params = (filename,) if is_admin(user) else (filename, user["id"])
    if not g.db.execute(query, params).fetchone():
        abort(404)
    directory = current_app.extensions["galdren_settings"].upload_dir / "private" / "tickets"
    response = send_from_directory(directory, filename, max_age=0)
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _chat_user_id():
    user = current_user()
    if not is_admin(user):
        return int(user["id"])
    payload = request.get_json(silent=True) if request.is_json else {}
    if not isinstance(payload, dict):
        abort(400, description="Ожидается объект JSON.")
    try:
        user_id = int(request.args.get("user_id") or request.form.get("user_id") or payload.get("user_id") or 0)
        if not 0 <= user_id < 2**63:
            abort(400)
        return user_id
    except (TypeError, ValueError, OverflowError):
        abort(400)


@support.get("/chat")
@require_login
def chat():
    user = current_user()
    selected_user = _chat_user_id() if is_admin(user) else int(user["id"])
    if is_admin(user) and selected_user:
        customer = g.db.execute("SELECT username FROM site_users WHERE id = ?", (selected_user,)).fetchone()
        if not customer:
            abort(404)
    else:
        customer = None
    messages = [dict(row) for row in g.db.execute(
        "SELECT id, from_admin, text, file, created_at FROM chat_msgs WHERE user_id = ? ORDER BY id DESC LIMIT 100",
        (selected_user,),
    )]
    messages.reverse()
    for row in messages:
        if row["file"]:
            row["file_url"] = url_for("support.chat_file", filename=row["file"])
    if is_admin(user):
        g.db.execute("UPDATE chat_msgs SET read_admin = 1 WHERE user_id = ? AND from_admin = 0", (selected_user,))
    else:
        g.db.execute("UPDATE chat_msgs SET read_user = 1 WHERE user_id = ? AND from_admin = 1", (selected_user,))
    return render_template("chat.html", selected_user=selected_user, customer=customer, messages=messages)


@support.post("/chat/send")
@require_login
def chat_send():
    user = current_user()
    selected_user = _chat_user_id()
    if not selected_user:
        abort(400, description="Выберите диалог.")
    if is_admin(user) and not g.db.execute("SELECT 1 FROM site_users WHERE id = ?", (selected_user,)).fetchone():
        abort(404)
    if not rate_limit(f"chat-send:{user['id']}", limit=40, window_seconds=60):
        abort(429, description="Слишком много сообщений. Подождите минуту.")
    if request.is_json:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or not isinstance(payload.get("text", ""), str):
            abort(400, description="Ожидается текст сообщения.")
        text = payload.get("text", "").strip()
    else:
        text = request.form.get("text", "").strip()
    uploaded = None if request.is_json else request.files.get("file")
    if (not text and not (uploaded and uploaded.filename)) or len(text) > 4000:
        abort(400, description="Введите сообщение или приложите изображение.")
    file_name = None
    if uploaded and uploaded.filename:
        try:
            file_name = Path(save_image(uploaded, current_app.extensions["galdren_settings"].upload_dir, area="private/chat")).name
        except ValueError as exc:
            abort(400, description=str(exc))
    is_from_admin = int(is_admin(user))
    cursor = g.db.execute(
        "INSERT INTO chat_msgs(user_id, from_admin, text, file, created_at, read_admin, read_user) VALUES (?, ?, ?, ?, ?, ?, 0)",
        (selected_user, is_from_admin, text or None, file_name, now_iso(), int(is_from_admin)),
    )
    if request.is_json:
        return jsonify({"ok": True, "id": int(cursor.lastrowid)})
    return redirect(url_for("support.chat", user_id=selected_user) if is_admin(user) else url_for("support.chat"))


@support.get("/chat/poll")
@require_login
def chat_poll():
    user = current_user()
    selected_user = _chat_user_id() if is_admin(user) else int(user["id"])
    if is_admin(user) and not g.db.execute("SELECT 1 FROM site_users WHERE id = ?", (selected_user,)).fetchone():
        abort(404)
    try:
        after = int(request.args.get("after", "0"))
        if not 0 <= after < 2**63:
            abort(400)
    except ValueError:
        abort(400)
    rows = [dict(row) for row in g.db.execute(
        "SELECT id, from_admin, text, file, created_at FROM chat_msgs WHERE user_id = ? AND id > ? ORDER BY id LIMIT 100",
        (selected_user, after),
    )]
    for row in rows:
        if row["file"]:
            row["file_url"] = url_for("support.chat_file", filename=row["file"])
    if rows:
        last_read_id = rows[-1]["id"]
        if is_admin(user):
            g.db.execute("UPDATE chat_msgs SET read_admin = 1 WHERE user_id = ? AND from_admin = 0 AND id <= ?", (selected_user, last_read_id))
        else:
            g.db.execute("UPDATE chat_msgs SET read_user = 1 WHERE user_id = ? AND from_admin = 1 AND id <= ?", (selected_user, last_read_id))
    return jsonify({"messages": rows})


@support.get("/chat/file/<path:filename>")
@require_login
def chat_file(filename: str):
    if Path(filename).name != filename:
        abort(404)
    user = current_user()
    query = "SELECT 1 FROM chat_msgs WHERE file=?" + ("" if is_admin(user) else " AND user_id=?")
    params = (filename,) if is_admin(user) else (filename, user["id"])
    if not g.db.execute(query, params).fetchone():
        abort(404)
    directory = current_app.extensions["galdren_settings"].upload_dir / "private" / "chat"
    response = send_from_directory(directory, filename, max_age=0)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@support.get("/chat/unread")
@require_login
def chat_unread():
    user = current_user()
    if is_admin(user):
        count = g.db.execute("SELECT COUNT(*) FROM chat_msgs WHERE from_admin = 0 AND read_admin = 0").fetchone()[0]
    else:
        count = g.db.execute("SELECT COUNT(*) FROM chat_msgs WHERE user_id = ? AND from_admin = 1 AND read_user = 0", (user["id"],)).fetchone()[0]
    return jsonify({"unread": count})
