"""Registration, sign-in, profile editing and account-owned requests."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, session, url_for

from galdren.db import transaction
from galdren.security import current_user, hash_password, is_admin, rate_limit, require_login
from galdren.services import authenticate_site_user, create_site_user, now_iso
from galdren.uploads import save_image

accounts = Blueprint("accounts", __name__)


def _safe_next_url(value: str | None) -> str | None:
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return None
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc:
        return None
    return value


def _password_reset_digest(code: str) -> str:
    key = str(current_app.config["SECRET_KEY"]).encode("utf-8")
    return hmac.new(key, code.encode("ascii"), hashlib.sha256).hexdigest()


def _send_password_reset_code(code: str) -> bool:
    cfg = current_app.extensions["galdren_settings"]
    if not cfg.bot_token or not cfg.owner_id:
        return False
    message = (
        "Код восстановления доступа GALDREN UNIVERSE: " + code + "\n"
        "Он действует 10 минут. Если вы не запрашивали восстановление, "
        "просто проигнорируйте это сообщение. Не пересылайте код."
    )
    body = urllib.parse.urlencode({"chat_id": cfg.owner_id, "text": message}).encode("utf-8")
    api_url = f"https://api.telegram.org/bot{cfg.bot_token}/sendMessage"
    try:
        with urllib.request.urlopen(urllib.request.Request(api_url, data=body), timeout=6) as response:
            result = json.loads(response.read().decode("utf-8"))
            return 200 <= response.status < 300 and result.get("ok") is True
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        current_app.logger.warning("Password recovery message could not be delivered")
        return False


def _render_password_reset(*, mode: str, username: str = "", message: str | None = None, error: str | None = None, status: int = 200):
    return render_template(
        "password_reset.html", mode=mode, username=username, message=message, error=error
    ), status


@accounts.route("/register", methods=["GET", "POST"])
def register():
    if request.method in {"GET", "HEAD"}:
        return render_template("auth.html", mode="register", error=None)
    ip = request.remote_addr or "unknown"
    if not rate_limit(f"register:{ip}", limit=5, window_seconds=3600):
        return render_template("auth.html", mode="register", error="Попробуйте зарегистрироваться позже."), 429
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    email = request.form.get("email", "").strip()
    try:
        user_id = create_site_user(g.db, username=username, password=password, email=email)
    except ValueError as exc:
        return render_template("auth.html", mode="register", error=str(exc)), 400
    except Exception as exc:
        if "UNIQUE constraint failed" in str(exc):
            return render_template("auth.html", mode="register", error="Этот логин уже занят."), 409
        raise
    session.clear()
    session["user_id"] = user_id
    session["auth_version"] = g.db.execute("SELECT salt FROM site_users WHERE id = ?", (user_id,)).fetchone()[0]
    session.permanent = True
    flash("Аккаунт создан. Добро пожаловать в GALDREN UNIVERSE.", "success")
    return redirect(url_for("accounts.edit_profile"))


@accounts.route("/login", methods=["GET", "POST"])
def login():
    if request.method in {"GET", "HEAD"}:
        return render_template("auth.html", mode="login", error=None)
    ip = request.remote_addr or "unknown"
    if not rate_limit(f"login:{ip}", limit=10, window_seconds=900):
        return render_template("auth.html", mode="login", error="Слишком много попыток. Попробуйте через 15 минут."), 429
    user = authenticate_site_user(g.db, request.form.get("username", ""), request.form.get("password", ""))
    if user is None:
        return render_template("auth.html", mode="login", error="Неверный логин или пароль."), 401
    target = _safe_next_url(request.form.get("next") or request.args.get("next"))
    session.clear()
    session["user_id"] = int(user["id"])
    session["auth_version"] = user["salt"]
    session.permanent = True
    g.db.execute("UPDATE site_users SET last_seen = ? WHERE id = ?", (now_iso(), user["id"]))
    return redirect(target or url_for("accounts.edit_profile"))


@accounts.route("/password/reset", methods=["GET", "POST"])
def password_reset():
    if request.method in {"GET", "HEAD"}:
        return _render_password_reset(mode="request")

    action = request.form.get("action", "request")
    username = request.form.get("username", "").strip()[:32]
    ip = request.remote_addr or "unknown"
    if action == "request":
        generic_message = "Если это аккаунт администратора, код отправлен владельцу в Telegram. Проверьте сообщения от бота."
        if not rate_limit(f"password-reset-ip:{ip}", limit=4, window_seconds=3600):
            return _render_password_reset(mode="code", username=username, message=generic_message)
        account = g.db.execute(
            "SELECT id FROM site_users WHERE username = ? COLLATE NOCASE AND role = 'admin' AND banned = 0",
            (username,),
        ).fetchone() if username else None
        cfg = current_app.extensions["galdren_settings"]
        if account and cfg.bot_token and cfg.owner_id:
            now = datetime.now(timezone.utc)
            created_at = now.isoformat(timespec="seconds")
            expires_at = (now + timedelta(minutes=10)).isoformat(timespec="seconds")
            recent_cutoff = (now - timedelta(hours=1)).isoformat(timespec="seconds")
            code = None
            reset_id = None
            with transaction(g.db):
                g.db.execute(
                    "DELETE FROM password_reset_codes WHERE created_at < ?",
                    ((now - timedelta(days=30)).isoformat(timespec="seconds"),),
                )
                recent = g.db.execute(
                    "SELECT COUNT(*) FROM password_reset_codes WHERE user_id = ? AND created_at >= ?",
                    (account["id"], recent_cutoff),
                ).fetchone()[0]
                if recent < 3:
                    code = f"{secrets.randbelow(100_000_000):08d}"
                    g.db.execute(
                        "UPDATE password_reset_codes SET used_at = ? WHERE user_id = ? AND used_at IS NULL",
                        (created_at, account["id"]),
                    )
                    reset_id = g.db.execute(
                        "INSERT INTO password_reset_codes(user_id, token_hash, created_at, expires_at) VALUES (?, ?, ?, ?)",
                        (account["id"], _password_reset_digest(code), created_at, expires_at),
                    ).lastrowid
            if reset_id is not None and not _send_password_reset_code(code):
                g.db.execute(
                    "UPDATE password_reset_codes SET used_at = ? WHERE id = ? AND used_at IS NULL",
                    (now_iso(), reset_id),
                )
        return _render_password_reset(mode="code", username=username, message=generic_message)

    if action == "reset":
        if not rate_limit(f"password-reset-verify:{ip}", limit=10, window_seconds=900):
            return _render_password_reset(
                mode="code", username=username, error="Слишком много попыток. Подождите 15 минут.", status=429
            )
        code = request.form.get("code", "").strip()
        password = request.form.get("password", "")
        password_confirm = request.form.get("password_confirm", "")
        if len(password) < 12 or len(password) > 256 or password != password_confirm:
            return _render_password_reset(
                mode="code", username=username, error="Новый пароль — от 12 до 256 символов; оба поля должны совпадать.", status=400
            )
        account = g.db.execute(
            "SELECT id FROM site_users WHERE username = ? COLLATE NOCASE AND role = 'admin' AND banned = 0",
            (username,),
        ).fetchone() if username else None
        now = now_iso()
        valid = False
        if account and len(code) == 8 and code.isascii() and code.isdecimal():
            with transaction(g.db):
                reset = g.db.execute(
                    "SELECT id, token_hash, expires_at, attempts FROM password_reset_codes "
                    "WHERE user_id = ? AND used_at IS NULL ORDER BY id DESC LIMIT 1",
                    (account["id"],),
                ).fetchone()
                if reset and reset["attempts"] < 5 and reset["expires_at"] > now:
                    valid = hmac.compare_digest(reset["token_hash"], _password_reset_digest(code))
                    if valid:
                        password_hash, salt = hash_password(password)
                        g.db.execute(
                            "UPDATE site_users SET pw_hash = ?, salt = ? WHERE id = ?",
                            (password_hash, salt, account["id"]),
                        )
                        g.db.execute(
                            "UPDATE password_reset_codes SET used_at = ? WHERE id = ?",
                            (now, reset["id"]),
                        )
                    else:
                        attempts = int(reset["attempts"]) + 1
                        g.db.execute(
                            "UPDATE password_reset_codes SET attempts = ?, used_at = ? WHERE id = ?",
                            (attempts, now if attempts >= 5 else None, reset["id"]),
                        )
        if not valid:
            return _render_password_reset(
                mode="code", username=username, error="Код неверный или устарел. Запросите новый код и попробуйте ещё раз.", status=400
            )
        session.clear()
        flash("Пароль обновлён. Теперь войдите в GALDREN UNIVERSE.", "success")
        return redirect(url_for("accounts.login"))

    return _render_password_reset(mode="request", username=username, error="Обновите страницу и повторите запрос.", status=400)


@accounts.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("public.home"))


@accounts.get("/me")
@require_login
def me():
    return redirect(url_for("public.profile", username=current_user()["username"]))


@accounts.route("/me/edit", methods=["GET", "POST"])
@require_login
def edit_profile():
    user = current_user()
    if request.method in {"GET", "HEAD"}:
        return render_template("edit_profile.html", user=user, error=None)
    username = user["username"]
    bio = request.form.get("bio", "").strip()
    email = request.form.get("email", "").strip()
    if len(bio) > 500 or len(email) > 254:
        return render_template("edit_profile.html", user=user, error="Биография — до 500 символов, email — до 254."), 400
    updates = {"bio": bio, "email": email}
    cfg = current_app.extensions["galdren_settings"]
    cfg.upload_dir.mkdir(parents=True, exist_ok=True)
    for field in ("avatar", "banner"):
        uploaded = request.files.get(field)
        if not uploaded or not uploaded.filename:
            continue
        try:
            updates[field] = save_image(uploaded, cfg.upload_dir, area="profiles")
        except ValueError as exc:
            return render_template("edit_profile.html", user=user, error=str(exc)), 400
    assignments = ", ".join(f"{field} = ?" for field in updates)
    g.db.execute(f"UPDATE site_users SET {assignments} WHERE id = ?", (*updates.values(), user["id"]))
    flash("Профиль обновлён.", "success")
    return redirect(url_for("public.profile", username=username))


@accounts.get("/order/my")
@require_login
def my_orders():
    user = current_user()
    leads = [dict(row) for row in g.db.execute(
        "SELECT id, name, task, budget, status, created_at, order_id FROM leads WHERE source = 'website' AND user_id = ? ORDER BY id DESC",
        (user["id"],),
    )]
    return render_template("my_orders.html", leads=leads)


@accounts.get("/lead/<int:lead_id>")
@require_login
def lead_detail(lead_id: int):
    user = current_user()
    lead = g.db.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
    if not lead or (not is_admin(user) and (lead["source"] != "website" or lead["user_id"] != user["id"])):
        abort(404)
    order = g.db.execute("SELECT lower(status) AS status FROM orders WHERE id = ?", (lead["order_id"],)).fetchone()
    return render_template("lead.html", lead=dict(lead), order=order)


@accounts.route("/lead/<int:lead_id>/review", methods=["GET", "POST"])
@require_login
def lead_review(lead_id: int):
    user = current_user()
    lead = g.db.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
    if not lead or (not is_admin(user) and (lead["source"] != "website" or lead["user_id"] != user["id"])):
        abort(404)
    if not g.db.execute(
        "SELECT 1 FROM orders WHERE id = ? AND lower(status) IN ('closed', 'done')",
        (lead["order_id"],),
    ).fetchone():
        abort(404)
    if request.method in {"GET", "HEAD"}:
        return render_template("review_form.html", lead=dict(lead), error=None)
    try:
        stars = int(request.form.get("stars", "0"))
    except ValueError:
        stars = 0
    text = request.form.get("text", "").strip()
    if stars not in range(1, 6) or not text or len(text) > 2000 or request.form.get("review_consent") != "yes":
        return render_template("review_form.html", lead=dict(lead), error="Оцените работу, напишите отзыв до 2000 символов и подтвердите публикацию текста после модерации."), 400
    with transaction(g.db):
        if not g.db.execute(
            "SELECT 1 FROM orders JOIN leads ON leads.order_id = orders.id "
            "WHERE leads.id = ? AND lower(orders.status) IN ('closed', 'done')",
            (lead_id,),
        ).fetchone():
            abort(409, description="Заказ больше недоступен для отзыва.")
        if g.db.execute("SELECT 1 FROM reviews WHERE order_id = ?", (lead["order_id"],)).fetchone():
            flash("Для этого заказа отзыв уже отправлен.", "error")
            return redirect(url_for("accounts.my_orders"))
        g.db.execute(
            "INSERT INTO reviews(order_id, user_id, name, stars, rtext, status, created, pub_format, work_consent) "
            "VALUES (?, ?, ?, ?, ?, 'pending', ?, 'text', ?)",
            (lead["order_id"], user["id"], user["username"], stars, text, now_iso(),
             int(request.form.get("work_consent") == "yes")),
        )
    flash("Отзыв отправлен на проверку.", "success")
    return redirect(url_for("accounts.my_orders"))
