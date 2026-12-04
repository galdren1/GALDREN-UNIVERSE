"""Owner-only moderation, order and content management."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, url_for

from galdren.security import current_user, rate_limit, require_admin
from galdren.services import create_order_from_lead, now_iso, update_lead_status
from galdren.uploads import save_image

admin = Blueprint("admin", __name__, url_prefix="/admin")


@admin.get("")
@require_admin
def dashboard():
    counts = {
        "new_leads": g.db.execute("SELECT COUNT(*) FROM leads WHERE status = 'new'").fetchone()[0],
        "active_orders": g.db.execute("SELECT COUNT(*) FROM orders WHERE lower(coalesce(status,'')) NOT IN ('closed','done','архив')").fetchone()[0],
        "pending_reviews": g.db.execute("SELECT COUNT(*) FROM reviews WHERE lower(coalesce(status,'')) IN ('pending','draft','на модерации')").fetchone()[0],
        "open_tickets": g.db.execute("SELECT COUNT(*) FROM tickets WHERE lower(coalesce(status,'')) NOT IN ('closed','closed_by_admin')").fetchone()[0],
    }
    latest = [dict(row) for row in g.db.execute("SELECT id, name, task, budget, status, created_at FROM leads ORDER BY id DESC LIMIT 8")]
    return render_template("admin/dashboard.html", counts=counts, leads=latest)


@admin.route("/leads", methods=["GET", "POST"])
@require_admin
def leads():
    if request.method == "POST":
        try:
            lead_id = int(request.form.get("lead_id", "0"))
            action = request.form.get("action", "")
            if action == "accept":
                create_order_from_lead(g.db, lead_id)
            elif action == "reject":
                update_lead_status(g.db, lead_id, "rejected")
            elif action in {"new", "in_progress", "closed", "archived"}:
                update_lead_status(g.db, lead_id, action)
            else:
                abort(400)
            flash("Статус заявки обновлён.", "success")
        except (ValueError, LookupError) as exc:
            flash(str(exc), "error")
        return redirect(url_for("admin.leads"))
    status = request.args.get("status", "")[:32]
    if status:
        rows = g.db.execute("SELECT * FROM leads WHERE status = ? ORDER BY id DESC LIMIT 200", (status,))
    else:
        rows = g.db.execute("SELECT * FROM leads ORDER BY id DESC LIMIT 200")
    return render_template("admin/leads.html", leads=[dict(row) for row in rows], selected_status=status)


@admin.get("/lead/<int:lead_id>")
@require_admin
def lead(lead_id: int):
    row = g.db.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
    if row is None:
        abort(404)
    return render_template("admin/lead.html", lead=dict(row))


@admin.post("/lead/<int:lead_id>/note")
@require_admin
def lead_note(lead_id: int):
    note = request.form.get("note", "").strip()
    if len(note) > 4000:
        abort(400, description="Заметка не должна превышать 4000 символов.")
    try:
        status = request.form.get("status", "new")
        if status == "accepted":
            create_order_from_lead(g.db, lead_id, note=note)
        else:
            update_lead_status(g.db, lead_id, status, note=note)
    except LookupError:
        abort(404)
    except ValueError as exc:
        abort(400, description=str(exc))
    flash("Заметка сохранена.", "success")
    return redirect(url_for("admin.lead", lead_id=lead_id))


@admin.post("/lead/<int:lead_id>/status")
@require_admin
def lead_status(lead_id: int):
    status = request.form.get("status", "new")
    try:
        if status == "accepted":
            create_order_from_lead(g.db, lead_id)
        else:
            update_lead_status(g.db, lead_id, status)
    except LookupError:
        abort(404)
    except ValueError as exc:
        abort(400, description=str(exc))
    return redirect(request.referrer or url_for("admin.lead", lead_id=lead_id))


@admin.get("/orders")
@require_admin
def orders():
    rows = [dict(row) for row in g.db.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 300")]
    return render_template("admin/orders.html", orders=rows)


@admin.post("/order/<int:order_id>")
@require_admin
def update_order(order_id: int):
    order = g.db.execute("SELECT id FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        abort(404)
    status = request.form.get("status", "active")[:32]
    if status not in {"active", "in_progress", "closed", "done", "archived"}:
        abort(400, description="Недопустимый статус заказа.")
    stage = request.form.get("stage", "")[:64]
    price = request.form.get("price", "").strip()[:120]
    paid_text = request.form.get("paid", "0").strip().replace(" ", "").replace(",", ".")
    try:
        paid_value = Decimal(paid_text or "0")
    except InvalidOperation as exc:
        abort(400, description="Укажите числовую сумму полученной оплаты.")
    if not paid_value.is_finite() or paid_value < 0 or paid_value > Decimal("1000000000"):
        abort(400, description="Сумма оплаты должна быть от 0 до 1 000 000 000.")
    paid = float(paid_value)
    g.db.execute(
        "UPDATE orders SET status = ?, stage = ?, price = ?, paid = ?, closed_at = "
        "CASE WHEN ? IN ('closed','done') THEN coalesce(closed_at, ?) ELSE closed_at END WHERE id = ?",
        (status, stage, price, paid, status, now_iso(), order_id),
    )
    flash("Заказ обновлён.", "success")
    return redirect(url_for("admin.orders"))


@admin.get("/reviews")
@require_admin
def reviews():
    rows = [dict(row) for row in g.db.execute("SELECT * FROM reviews ORDER BY id DESC LIMIT 300")]
    return render_template("admin/reviews.html", reviews=rows)


def _set_review_status(review_id: int, status: str):
    if status not in {"pending", "published", "hidden", "rejected"}:
        abort(400)
    review = g.db.execute("SELECT id, pub_format FROM reviews WHERE id = ?", (review_id,)).fetchone()
    if not review:
        abort(404)
    in_flight = g.db.execute("SELECT 1 FROM reviews WHERE id=? AND rev_msg='publishing'", (review_id,)).fetchone()
    if in_flight:
        abort(409, description="Отзыв сейчас отправляется в канал. Повторите позже.")
    if status == "published" and not review["pub_format"] and g.db.execute(
        "SELECT 1 FROM reviews WHERE id = ? AND status = 'published'", (review_id,)
    ).fetchone() is None:
        abort(409, description="Для новой публикации требуется явное согласие автора.")
    g.db.execute("UPDATE reviews SET status = ? WHERE id = ?", (status, review_id))
    flash("Статус отзыва обновлён.", "success")
    return redirect(url_for("admin.reviews"))


@admin.post("/review/<int:review_id>")
@require_admin
def update_review(review_id: int):
    return _set_review_status(review_id, request.form.get("status", "pending"))


@admin.post("/review/<int:review_id>/<action>")
@require_admin
def review_action(review_id: int, action: str):
    status = {
        "approve": "published", "publish": "published", "hide": "hidden",
        "reject": "rejected", "delete": "rejected",
    }.get(action)
    if status is None:
        abort(400)
    return _set_review_status(review_id, status)


@admin.get("/works")
@require_admin
def works():
    rows = [dict(row) for row in g.db.execute("SELECT * FROM works ORDER BY id DESC LIMIT 300")]
    return render_template("admin/works.html", works=rows)


@admin.route("/work/new", methods=["GET", "POST"])
@require_admin
def new_work():
    if request.method in {"GET", "HEAD"}:
        return render_template("admin/work_new.html", work=None)
    caption = request.form.get("caption", "").strip()[:300]
    category = request.form.get("category", "Дизайн").strip()[:80] or "Дизайн"
    upload = request.files.get("image") or request.files.get("img")
    if not upload or not upload.filename:
        abort(400, description="Выберите изображение для публикации.")
    try:
        local_file = save_image(
            upload,
            current_app.extensions["galdren_settings"].upload_dir,
            area="works",
        )
    except ValueError as exc:
        abort(400, description=str(exc))
    g.db.execute(
        "INSERT INTO works(file_id, caption, created, category, status, local_file) "
        "VALUES ('', ?, ?, ?, 'published', ?)",
        (caption, now_iso(), category, local_file),
    )
    flash("Работа добавлена в портфолио.", "success")
    return redirect(url_for("admin.works"))


@admin.route("/work/<int:work_id>", methods=["GET", "POST"])
@require_admin
def update_work(work_id: int):
    work = g.db.execute("SELECT * FROM works WHERE id = ?", (work_id,)).fetchone()
    if work is None:
        abort(404)
    if request.method in {"GET", "HEAD"}:
        return render_template("admin/work_new.html", work=dict(work))
    if work["status"] == "publishing":
        abort(409, description="Работа сейчас отправляется в канал. Повторите позже.")
    status = request.form.get("status", work["status"] or "draft")
    if status not in {"draft", "published", "public", "hidden", "rejected", "archived"}:
        abort(400)
    caption = request.form.get("caption", work["caption"] or "").strip()[:300]
    category = request.form.get("category", work["category"] or "Дизайн").strip()[:80] or "Дизайн"
    local_file = work["local_file"]
    upload = request.files.get("image") or request.files.get("img")
    if upload and upload.filename:
        try:
            local_file = save_image(
                upload,
                current_app.extensions["galdren_settings"].upload_dir,
                area="works",
            )
        except ValueError as exc:
            abort(400, description=str(exc))
        g.db.execute(
            "UPDATE works SET caption=?, category=?, status=?, local_file=?, file_id='' WHERE id=?",
            (caption, category, status, local_file, work_id),
        )
    else:
        g.db.execute(
            "UPDATE works SET caption=?, category=?, status=? WHERE id=?",
            (caption, category, status, work_id),
        )
    flash("Работа обновлена.", "success")
    return redirect(url_for("admin.works"))


@admin.post("/work/<int:work_id>/toggle")
@require_admin
def toggle_work(work_id: int):
    row = g.db.execute("SELECT status FROM works WHERE id = ?", (work_id,)).fetchone()
    if row is None:
        abort(404)
    status = "published" if row["status"] in {"archived", "hidden", "draft", "rejected"} else "archived"
    return _save_work_status(work_id, status)


def _save_work_status(work_id: int, status: str):
    if g.db.execute("SELECT 1 FROM works WHERE id=? AND status='publishing'", (work_id,)).fetchone():
        abort(409, description="Работа сейчас отправляется в канал. Повторите позже.")
    cursor = g.db.execute("UPDATE works SET status = ? WHERE id = ?", (status, work_id))
    if cursor.rowcount == 0:
        abort(404)
    flash("Публикация портфолио обновлена.", "success")
    return redirect(url_for("admin.works"))


@admin.post("/work/<int:work_id>/delete")
@require_admin
def archive_work(work_id: int):
    if request.form.get("confirm") != "yes":
        abort(400, description="Подтвердите архивирование работы.")
    return _save_work_status(work_id, "archived")


@admin.get("/promos")
@require_admin
def promos():
    rows = [dict(row) for row in g.db.execute("SELECT * FROM promos ORDER BY code")]
    return render_template("admin/promos.html", promos=rows, error=None)


@admin.post("/promos")
@require_admin
def create_promo():
    code = request.form.get("code", "").strip().upper()
    try:
        percent = int(request.form.get("percent", "0"))
        max_uses = int(request.form.get("max_uses", "0"))
    except ValueError:
        abort(400, description="Укажите числовые значения скидки и лимита.")
    expires = request.form.get("expires", "").strip()
    if not 3 <= len(code) <= 32 or not code.replace("_", "").isalnum() or not 1 <= percent <= 100:
        abort(400, description="Проверьте код и процент скидки.")
    if max_uses < 0 or max_uses > 1_000_000:
        abort(400, description="Лимит должен быть от 0 до 1 000 000.")
    if expires:
        try:
            datetime.fromisoformat(expires)
        except ValueError:
            abort(400, description="Дата окончания указана некорректно.")
    try:
        g.db.execute(
            "INSERT INTO promos(code, percent, expires, max_uses, used_count, created, kind) VALUES (?, ?, ?, ?, 0, ?, 'percent')",
            (code, percent, expires or None, max_uses or None, now_iso()),
        )
    except Exception as exc:
        if "UNIQUE constraint failed" in str(exc):
            abort(409, description="Такой промокод уже существует.")
        raise
    flash("Промокод создан.", "success")
    return redirect(url_for("admin.promos"))


@admin.get("/users")
@require_admin
def users():
    rows = [dict(row) for row in g.db.execute(
        "SELECT id, username, email, role, banned, created_at, last_seen FROM site_users ORDER BY id DESC LIMIT 500"
    )]
    return render_template("admin/users.html", users=rows)


@admin.post("/user/<int:user_id>/block")
@require_admin
def block_user(user_id: int):
    from flask import current_app
    owner = g.db.execute("SELECT id FROM site_users WHERE role = 'admin' ORDER BY id LIMIT 1").fetchone()
    if owner and owner["id"] == user_id:
        abort(400, description="Нельзя заблокировать единственный аккаунт администратора.")
    cursor = g.db.execute("UPDATE site_users SET banned = 1 WHERE id = ?", (user_id,))
    if cursor.rowcount == 0:
        abort(404)
    current_app.logger.info("Account blocked id=%s by admin", user_id)
    flash("Аккаунт заблокирован.", "success")
    return redirect(url_for("admin.users"))


@admin.post("/user/<int:user_id>/unblock")
@require_admin
def unblock_user(user_id: int):
    cursor = g.db.execute("UPDATE site_users SET banned = 0 WHERE id = ?", (user_id,))
    if cursor.rowcount == 0:
        abort(404)
    flash("Доступ восстановлен.", "success")
    return redirect(url_for("admin.users"))


@admin.get("/tickets")
@require_admin
def tickets():
    rows = [dict(row) for row in g.db.execute(
        "SELECT t.*, u.username FROM tickets t LEFT JOIN site_users u ON u.id = t.user_id ORDER BY t.id DESC LIMIT 300"
    )]
    return render_template("admin/tickets.html", tickets=rows)


@admin.post("/ticket/<int:ticket_id>/status")
@require_admin
def ticket_status(ticket_id: int):
    status = request.form.get("status", "open")
    if status not in {"open", "in_progress", "closed"}:
        abort(400)
    cursor = g.db.execute("UPDATE tickets SET status = ?, updated_at = ? WHERE id = ?", (status, now_iso(), ticket_id))
    if cursor.rowcount == 0:
        abort(404)
    return redirect(url_for("admin.tickets"))


@admin.get("/chats")
@require_admin
def chats():
    rows = [dict(row) for row in g.db.execute(
        "SELECT c.user_id, u.username, MAX(c.created_at) AS latest, "
        "SUM(CASE WHEN c.read_admin = 0 AND c.from_admin = 0 THEN 1 ELSE 0 END) AS unread "
        "FROM chat_msgs c LEFT JOIN site_users u ON u.id = c.user_id GROUP BY c.user_id ORDER BY latest DESC LIMIT 200"
    )]
    return render_template("admin/chats.html", chats=rows)


@admin.route("/chat/<int:user_id>", methods=["GET", "POST"])
@require_admin
def admin_chat(user_id: int):
    if not g.db.execute("SELECT 1 FROM site_users WHERE id = ?", (user_id,)).fetchone():
        abort(404)
    if request.method == "POST":
        user = current_user()
        if not rate_limit(f"admin-chat:{user['id']}", limit=60, window_seconds=60):
            abort(429, description="Слишком много сообщений. Подождите минуту.")
        text = request.form.get("text", "").strip()
        upload = request.files.get("file")
        if len(text) > 4000 or (not text and not (upload and upload.filename)):
            abort(400, description="Введите сообщение или приложите изображение.")
        filename = None
        if upload and upload.filename:
            try:
                path = save_image(
                    upload,
                    current_app.extensions["galdren_settings"].upload_dir,
                    area="private/chat",
                )
            except ValueError as exc:
                abort(400, description=str(exc))
            filename = Path(path).name
        g.db.execute(
            "INSERT INTO chat_msgs(user_id, from_admin, text, file, created_at, read_admin, read_user) "
            "VALUES (?, 1, ?, ?, ?, 1, 0)",
            (user_id, text or None, filename, now_iso()),
        )
    return redirect(url_for("support.chat", user_id=user_id))
