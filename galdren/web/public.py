"""Public landing, profile, portfolio, search and order routes."""

from __future__ import annotations

import json
import io
import mimetypes
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, send_file, send_from_directory, session, url_for

from galdren.security import current_user, is_admin, rate_limit
from galdren.services import create_lead
from galdren.settings import Settings

public = Blueprint("public", __name__)


@public.get("/favicon.ico")
def favicon():
    return send_file(
        Path(current_app.static_folder) / "favicon.svg",
        mimetype="image/svg+xml",
        max_age=3600,
    )


def _items(query: str, params=()):
    return [dict(row) for row in g.db.execute(query, params).fetchall()]


def _notify_owner(lead_id: int) -> bool:
    cfg: Settings = current_app.extensions["galdren_settings"]
    if not cfg.bot_token or not cfg.owner_id:
        return False
    lead = g.db.execute("SELECT id, name, task, budget, service, contact FROM leads WHERE id = ?", (lead_id,)).fetchone()
    if not lead:
        return False
    text = (
        f"Новая заявка #{lead['id']} на сайте\n"
        f"Имя: {lead['name']}\nУслуга: {lead['service'] or 'не указана'}\n"
        f"Бюджет: {lead['budget'] or 'не указан'}\nЗадача: {lead['task']}"
    )
    body = urllib.parse.urlencode({
        "chat_id": cfg.owner_id,
        "text": text[:3900],
        "reply_markup": json.dumps({
            "inline_keyboard": [[
                {"text": "Открыть админку", "url": f"{cfg.public_base_url}/admin/leads"}
            ]]
        }),
    }).encode()
    url = f"https://api.telegram.org/bot{cfg.bot_token}/sendMessage"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=body), timeout=5) as response:
            return 200 <= response.status < 300
    except (urllib.error.URLError, TimeoutError, OSError):
        current_app.logger.warning("Owner notification failed for lead id=%s", lead_id)
        return False


@public.get("/")
def home():
    works = _items(
        "SELECT id, caption, category, local_file, file_id, created FROM works WHERE lower(coalesce(status,'')) "
        "IN ('published', 'public', 'опубликован') ORDER BY id DESC LIMIT 6"
    )
    reviews = _items(
        "SELECT id, name, stars, rtext, created FROM reviews WHERE lower(coalesce(status,'')) "
        "IN ('published', 'public', 'approved', 'опубликован') ORDER BY id DESC LIMIT 3"
    )
    counts = {
        "works": g.db.execute("SELECT COUNT(*) FROM works WHERE lower(coalesce(status,'')) IN ('published','public','опубликован')").fetchone()[0],
        "reviews": g.db.execute("SELECT COUNT(*) FROM reviews WHERE lower(coalesce(status,'')) IN ('published','public','approved','опубликован')").fetchone()[0],
    }
    return render_template("home.html", works=works, reviews=reviews, counts=counts)


@public.get("/profile/<username>")
def profile(username: str):
    if username.casefold() == "galdren":
        user = {"username": "GALDREN UNIVERSE", "public_id": "GALDREN", "bio": "Цифровая компания GALDREN UNIVERSE. Превращаем идеи в ясные и удобные продукты.", "avatar": None, "banner": None, "created_at": None}
        profile_fields = g.db.execute(
            "SELECT id, avatar, banner, bio, created_at FROM site_users "
            "WHERE username = 'GALDREN' COLLATE NOCASE AND role = 'admin' AND banned = 0"
        ).fetchone()
        if profile_fields:
            user.update({key: value for key, value in dict(profile_fields).items() if value})
        user_works = _items(
            "SELECT id, caption, category, local_file, file_id, created FROM works WHERE lower(coalesce(status,'')) "
            "IN ('published','public','опубликован') ORDER BY id DESC LIMIT 12"
        )
        user_reviews = _items(
            "SELECT id, name, stars, rtext, created FROM reviews WHERE lower(coalesce(status,'')) "
            "IN ('published','public','approved','опубликован') ORDER BY id DESC LIMIT 6"
        )
        counts = {
            "works": g.db.execute("SELECT COUNT(*) FROM works WHERE lower(coalesce(status,'')) IN ('published','public','опубликован')").fetchone()[0],
            "reviews": g.db.execute("SELECT COUNT(*) FROM reviews WHERE lower(coalesce(status,'')) IN ('published','public','approved','опубликован')").fetchone()[0],
        }
        return render_template("profile.html", user=user, works=user_works, reviews=user_reviews, counts=counts, is_brand=True)
    user = g.db.execute(
        "SELECT id, username, public_id, bio, avatar, banner, created_at FROM site_users WHERE username = ? COLLATE NOCASE",
        (username,),
    ).fetchone()
    if user is None:
        abort(404)
    profile_user = dict(user)
    user_works = _items(
        "SELECT DISTINCT w.id, w.caption, w.category, w.local_file, w.file_id, w.created FROM works w "
        "JOIN reviews r ON r.work_id = w.id WHERE r.user_id = ? AND r.work_consent = 1 "
        "AND lower(coalesce(w.status,'')) IN ('published','public','опубликован') LIMIT 12",
        (profile_user["id"],),
    )
    return render_template("profile.html", user=profile_user, works=user_works, reviews=[], counts={"works": len(user_works), "reviews": 0}, is_brand=False)


@public.get("/works")
def works():
    category = request.args.get("category", "").strip()[:80]
    if category:
        items = _items(
            "SELECT id, caption, category, local_file, file_id, created FROM works WHERE lower(coalesce(status,'')) "
            "IN ('published','public','опубликован') AND category = ? ORDER BY id DESC",
            (category,),
        )
    else:
        items = _items(
            "SELECT id, caption, category, local_file, file_id, created FROM works WHERE lower(coalesce(status,'')) "
            "IN ('published','public','опубликован') ORDER BY id DESC"
        )
    categories = [row[0] for row in g.db.execute(
        "SELECT DISTINCT category FROM works WHERE category IS NOT NULL AND category != '' "
        "AND lower(coalesce(status,'')) IN ('published','public','опубликован') ORDER BY category"
    )]
    return render_template("works.html", works=items, categories=categories, selected_category=category)


@public.get("/work/<int:work_id>")
def work_detail(work_id: int):
    work = g.db.execute(
        "SELECT id, caption, category, local_file, file_id, created FROM works WHERE id = ? "
        "AND lower(coalesce(status,'')) IN ('published','public','опубликован')",
        (work_id,),
    ).fetchone()
    if not work:
        abort(404)
    return render_template("work.html", work=dict(work))


@public.get("/workimg/<int:work_id>")
def work_image(work_id: int):
    work = g.db.execute("SELECT local_file, file_id, status FROM works WHERE id = ?", (work_id,)).fetchone()
    if not work:
        abort(404)
    public_status = (work["status"] or "").casefold() in {"published", "public", "опубликован"}
    if not public_status and not is_admin(current_user()):
        abort(404)
    if work["local_file"]:
        return _uploaded_file(work["local_file"])
    return _telegram_image(work["file_id"], work_id)


def _telegram_image(file_id: str | None, work_id: int):
    cfg: Settings = current_app.extensions["galdren_settings"]
    if not file_id or not cfg.bot_token:
        abort(404)
    api_root = f"https://api.telegram.org/bot{cfg.bot_token}"
    try:
        with urllib.request.urlopen(
            f"{api_root}/getFile?file_id={urllib.parse.quote(file_id, safe='')}", timeout=6
        ) as response:
            metadata = json.loads(response.read(64 * 1024))
        if not metadata.get("ok"):
            abort(404)
        remote_path = str(metadata.get("result", {}).get("file_path", ""))
        if not remote_path or ".." in Path(remote_path).parts:
            abort(404)
        extension = Path(remote_path).suffix.lower()
        mime_type = mimetypes.types_map.get(extension)
        if mime_type not in {"image/jpeg", "image/png", "image/webp", "image/gif"}:
            abort(404)
        file_url = f"https://api.telegram.org/file/bot{cfg.bot_token}/{urllib.parse.quote(remote_path, safe='/')}"
        with urllib.request.urlopen(file_url, timeout=8) as response:
            payload = response.read(8 * 1024 * 1024 + 1)
        if len(payload) > 8 * 1024 * 1024:
            abort(413)
        signatures = {
            "image/jpeg": payload.startswith(b"\xff\xd8\xff"),
            "image/png": payload.startswith(b"\x89PNG\r\n\x1a\n"),
            "image/webp": payload.startswith(b"RIFF") and payload[8:12] == b"WEBP",
            "image/gif": payload.startswith((b"GIF87a", b"GIF89a")),
        }
        if not signatures[mime_type]:
            abort(404)
        response = send_file(io.BytesIO(payload), mimetype=mime_type, max_age=0)
        response.cache_control.no_cache = True
        return response
    except (OSError, ValueError):
        current_app.logger.warning("Telegram portfolio image unavailable for work id=%s", work_id)
        abort(404)


@public.get("/avatar/<path:filename>")
def avatar(filename: str):
    if not g.db.execute(
        "SELECT 1 FROM site_users WHERE coalesce(banned, 0) = 0 AND (avatar = ? OR banner = ?)",
        (filename, filename),
    ).fetchone():
        abort(404)
    return _uploaded_file(filename)


def _uploaded_file(filename: str | None):
    if not filename:
        abort(404)
    uploads = current_app.extensions["galdren_settings"].upload_dir
    relative = Path(filename)
    if relative.is_absolute() or any(part in {".", ".."} for part in relative.parts):
        abort(404)
    if relative.parts and relative.parts[0] == "private":
        abort(404)
    target = (uploads / relative).resolve()
    if not target.is_relative_to(uploads.resolve()) or not target.is_file():
        abort(404)
    response = send_from_directory(target.parent, target.name, max_age=0)
    response.cache_control.no_cache = True
    return response


@public.route("/order/new", methods=["GET", "POST"])
@public.route("/order", methods=["GET", "POST"])
def order_new():
    if request.method in {"GET", "HEAD"}:
        return render_template("order.html", error=None)
    ip = request.remote_addr or "unknown"
    if not rate_limit(f"order:{ip}", limit=5, window_seconds=3600):
        return render_template("order.html", error="Слишком много заявок. Попробуйте позже."), 429
    name = request.form.get("name", "").strip()
    task = request.form.get("task", "").strip()
    budget = request.form.get("budget", "").strip()
    service = request.form.get("service", "").strip()
    if not name or not task or len(name) > 120 or len(task) > 4000:
        return render_template("order.html", error="Заполните имя и задачу. Описание — до 4000 символов."), 400
    user = current_user()
    contact = request.form.get("contact", "").strip()
    if (not user and not contact) or len(contact) > 254:
        return render_template("order.html", error="Укажите контакт для ответа (до 254 символов)."), 400
    try:
        lead_id = create_lead(
            g.db, user_id=user["id"] if user else 0,
            username=user["username"] if user else "", name=name, task=task,
            budget=budget, service=service, source="website", contact=contact,
        )
    except ValueError as exc:
        return render_template("order.html", error=str(exc)), 400
    session["submitted_lead_id"] = lead_id
    _notify_owner(lead_id)
    flash("Заявка сохранена. GALDREN UNIVERSE свяжется с вами после знакомства с задачей.", "success")
    return redirect(url_for("public.order_success", lead_id=lead_id), code=303)


@public.get("/order/sent/<int:lead_id>")
def order_success(lead_id: int):
    if session.get("submitted_lead_id") != lead_id or not g.db.execute(
        "SELECT 1 FROM leads WHERE id = ? AND source = 'website'", (lead_id,)
    ).fetchone():
        abort(404)
    return render_template("order_success.html", lead_id=lead_id)


@public.get("/search")
def search():
    query = request.args.get("q", "").strip()[:120]
    if not query:
        return render_template("search.html", query=query, works=[])
    pattern = f"%{query}%"
    results = _items(
        "SELECT id, caption, category, local_file, file_id, created FROM works WHERE lower(coalesce(status,'')) "
        "IN ('published','public','опубликован') AND (caption LIKE ? OR category LIKE ?) ORDER BY id DESC LIMIT 30",
        (pattern, pattern),
    )
    return render_template("search.html", query=query, works=results)
