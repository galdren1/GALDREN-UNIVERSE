"""Flask app factory and shared request setup."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from flask import Flask, abort, g, render_template, request
from werkzeug.middleware.proxy_fix import ProxyFix

from galdren.db import connect
from galdren.security import csrf_token, current_user, verify_csrf
from galdren.settings import Settings, load_settings


def create_app(settings: Settings | None = None, *, database_path: str | Path | None = None) -> Flask:
    cfg = settings or load_settings()
    app = Flask(__name__, template_folder="templates", static_folder="static")
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    app.config.update(
        SECRET_KEY=cfg.secret_key,
        MAX_CONTENT_LENGTH=8 * 1024 * 1024,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=cfg.production,
        PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 14,
        GALDREN_SETTINGS=cfg,
        GALDREN_DATABASE_PATH=Path(database_path).resolve() if database_path else cfg.database_path,
    )
    app.extensions["galdren_settings"] = cfg

    @app.before_request
    def open_database_and_check_forms():
        try:
            g.db = connect(app.config["GALDREN_DATABASE_PATH"], settings=cfg)
        except (OSError, sqlite3.Error) as exc:
            raise RuntimeError("GALDREN database is unavailable; check the configured path and schema.") from exc
        if request.method == "POST":
            verify_csrf()

    @app.teardown_request
    def close_database(_error=None):
        connection = g.pop("db", None)
        if connection is not None:
            connection.close()

    @app.after_request
    def security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
            "base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
        )
        return response

    @app.context_processor
    def inject_shared_template_values():
        return {"current_user": current_user(), "csrf_token": csrf_token, "settings": cfg}

    @app.errorhandler(400)
    def bad_request(error):
        return render_template("error.html", code=400, message=getattr(error, "description", "Проверьте отправленные данные.")), 400

    @app.errorhandler(401)
    def unauthorized(_error):
        return render_template("error.html", code=401, message="Войдите в аккаунт, чтобы открыть эту страницу."), 401

    @app.errorhandler(403)
    def forbidden(_error):
        return render_template("error.html", code=403, message="У вас нет доступа к этому разделу."), 403

    @app.errorhandler(404)
    def not_found(_error):
        return render_template("error.html", code=404, message="Страница не найдена."), 404

    @app.errorhandler(413)
    def too_large(_error):
        return render_template("error.html", code=413, message="Файл превышает лимит 8 МБ."), 413

    from galdren.web.accounts import accounts
    from galdren.web.admin import admin
    from galdren.web.public import public
    from galdren.web.support import support

    app.register_blueprint(public)
    app.register_blueprint(accounts)
    app.register_blueprint(support)
    app.register_blueprint(admin)
    return app
