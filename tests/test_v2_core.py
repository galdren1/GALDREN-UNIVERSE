from __future__ import annotations

import asyncio
import hashlib
import io
import re
import sqlite3
import tempfile
import unittest
import urllib.parse
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from galdren.db import database_session, migrate_database
from galdren.security import hash_password, verify_password
from galdren.services import create_lead, create_order_from_lead, create_site_user, validate_promo
from galdren.settings import Settings
from galdren.telegram.router import (
    _claim_promo_broadcast,
    _create_promo_broadcast,
    _owner,
    _parse_deadline,
    _parse_manual_order,
    _parse_price,
    _promo_recipient_count,
    _promo_recipients,
    _set_marketing_opt_in,
    _save_telegram_review,
    confirm_promo_broadcast,
    admin_command,
    menu_faq,
    menu_main,
    my_orders,
    start,
)
from galdren.web import create_app


def make_settings(root: Path, database: Path, *, owner_id: int | None = None, bot_token: str | None = None) -> Settings:
    return Settings(
        database_path=database,
        secret_key="test-only-secret-key",
        bot_token=bot_token,
        owner_id=owner_id,
        upload_dir=root / "uploads",
        backup_dir=root / "backups",
        environment="test",
        public_base_url="http://localhost:5000",
    )


def authenticate_test_client(client, database: Path, user_id: int, csrf_token: str = "test-csrf") -> None:
    with database_session(database) as db:
        salt = db.execute("SELECT salt FROM site_users WHERE id = ?", (user_id,)).fetchone()[0]
    with client.session_transaction() as session:
        session["user_id"] = user_id
        session["auth_version"] = salt
        session["csrf_token"] = csrf_token


def csrf_for(client) -> str:
    with client.session_transaction() as session:
        return session["csrf_token"]


class V2CoreTests(unittest.TestCase):
    def test_additive_migration_keeps_legacy_data_and_creates_verified_backup(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = root / "legacy.db"
            with closing(sqlite3.connect(database)) as db:
                db.execute("CREATE TABLE leads (id INTEGER PRIMARY KEY, name TEXT, task TEXT)")
                db.execute("INSERT INTO leads(id, name, task) VALUES (7, 'synthetic', 'test row')")
                db.execute("CREATE TABLE users (user_id INTEGER PRIMARY KEY, name TEXT, username TEXT, joined TEXT)")
                db.execute("INSERT INTO users(user_id, name, username, joined) VALUES (71, 'legacy test user', 'legacy_user', 'test')")
                db.commit()
            backup = migrate_database(database, backup_dir=root / "backups")
            self.assertIsNotNone(backup)
            with closing(sqlite3.connect(database)) as db:
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(db.execute("SELECT id, name, task FROM leads").fetchone(), (7, "synthetic", "test row"))
                legacy_user = db.execute(
                    "SELECT user_id, marketing_opt_in FROM users WHERE user_id=71"
                ).fetchone()
                self.assertEqual(tuple(legacy_user), (71, 0))
                self.assertIsNotNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='promo_broadcasts'").fetchone())
                self.assertIsNotNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='site_users'").fetchone())
            with closing(sqlite3.connect(backup)) as db:
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(db.execute("SELECT COUNT(*) FROM leads").fetchone()[0], 1)

    def test_migration_is_additive_and_repeatable(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = root / "fresh.db"
            migrate_database(database, backup_dir=root / "backups")
            migrate_database(database, backup_dir=root / "backups")
            with closing(sqlite3.connect(database)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM schema_migrations WHERE version=1").fetchone()[0], 1)
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_new_and_legacy_password_hashes_verify(self):
        stored, salt = hash_password("correct horse battery")
        self.assertTrue(verify_password("correct horse battery", stored, salt))
        self.assertFalse(verify_password("wrong password", stored, salt))
        legacy_salt = "legacy-test-salt"
        legacy_hash = hashlib.pbkdf2_hmac("sha256", b"legacy test password", legacy_salt.encode(), 200_000).hex()
        self.assertTrue(verify_password("legacy test password", legacy_hash, legacy_salt))

    def test_site_user_registration_and_login(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = root / "test.db"
            migrate_database(database)
            with database_session(database) as db:
                user_id = create_site_user(db, username="test_user", password="long-enough-password")
                user = db.execute("SELECT * FROM site_users WHERE id = ?", (user_id,)).fetchone()
                self.assertTrue(verify_password("long-enough-password", user["pw_hash"], user["salt"]))
                with self.assertRaises(ValueError):
                    create_site_user(db, username="TEST_USER", password="another-long-password")

    def test_promocode_is_redeemed_atomically_and_order_creation_is_idempotent(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = root / "test.db"
            migrate_database(database)
            with database_session(database) as db:
                db.execute(
                    "INSERT INTO promos(code, percent, max_uses, used_count, created) VALUES ('HELLO10', 10, 1, 0, 'test')"
                )
                lead_id = create_lead(
                    db, user_id=321, name="Synthetic", task="A sample project request", promo="HELLO10", discount=99
                )
                self.assertEqual(db.execute("SELECT discount FROM leads WHERE id = ?", (lead_id,)).fetchone()[0], 10)
                self.assertEqual(db.execute("SELECT used_count FROM promos WHERE code='HELLO10'").fetchone()[0], 1)
                with self.assertRaises(ValueError):
                    create_lead(db, user_id=654, name="Second", task="Another sample request", promo="HELLO10")
                order_id = create_order_from_lead(db, lead_id)
                self.assertEqual(create_order_from_lead(db, lead_id), order_id)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 1)
                self.assertIsNone(db.execute("SELECT lead_user FROM orders WHERE id = ?", (order_id,)).fetchone()[0])

    def test_public_pages_order_form_and_admin_guard(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = root / "test.db"
            migrate_database(database)
            app = create_app(make_settings(root, database), database_path=database)
            app.config["TESTING"] = True
            client = app.test_client()
            proxy_state = {}
            def capture_proxy_state():
                from flask import request
                proxy_state["secure"] = request.is_secure
                proxy_state["host"] = request.host
            app.before_request(capture_proxy_state)
            proxied = client.get("/login", headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "galdren.test"})
            self.assertTrue(proxy_state["secure"])
            self.assertEqual(proxy_state["host"], "galdren.test")
            for path in ("/", "/profile/GALDREN", "/works", "/order/new", "/favicon.ico"):
                response = client.get(path)
                self.assertEqual(response.status_code, 200, path)
                self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
                self.assertIn("default-src 'self'", response.headers["Content-Security-Policy"])
                if path == "/favicon.ico":
                    self.assertEqual(response.mimetype, "image/svg+xml")
                response.close()
            self.assertEqual(client.get("/admin").status_code, 403)
            support_response = client.get("/support")
            self.assertEqual(support_response.status_code, 200)
            self.assertIn("GALDREN UNIVERSE", support_response.get_data(as_text=True))
            self.assertIn(b"data-theme-toggle", support_response.data)
            support_response.close()
            theme_css = client.get("/static/theme.css")
            self.assertEqual(theme_css.status_code, 200)
            self.assertIn(b"data-theme=\"dark\"", theme_css.data)
            theme_css.close()
            with client.session_transaction() as session:
                token = session["csrf_token"]
            rejected = client.post("/order/new", data={"name": "Synthetic", "task": "A test request"})
            self.assertEqual(rejected.status_code, 400)
            response = client.post("/order/new", data={
                "csrf_token": token, "name": "Synthetic", "task": "A test request for the new site", "contact": "test@example.invalid", "service": "Web design"
            })
            self.assertEqual(response.status_code, 303)
            self.assertEqual(client.get(response.headers["Location"]).status_code, 200)
            self.assertEqual(app.test_client().get(response.headers["Location"]).status_code, 404)
            with database_session(database) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM leads WHERE source='website'").fetchone()[0], 1)

    def test_login_limit_is_shared_across_app_instances(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = root / "test.db"
            migrate_database(database)
            settings = make_settings(root, database)
            clients = [
                create_app(settings, database_path=database).test_client()
                for _ in range(2)
            ]
            for client in clients:
                client.get("/login")
            for attempt in range(11):
                client = clients[attempt % 2]
                expected = 429 if attempt == 10 else 401
                self.assertEqual(client.post(
                    "/login",
                    data={"csrf_token": csrf_for(client), "username": "absent", "password": "test-only"},
                ).status_code, expected)
            with database_session(database) as db:
                row = db.execute("SELECT key, hits FROM rate_limit_windows").fetchone()
                self.assertEqual(row["hits"], 10)
                self.assertNotIn("127.0.0.1", row["key"])

    def test_lead_ownership_and_completed_order_review(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = root / "test.db"
            migrate_database(database)
            with database_session(database) as db:
                user_id = create_site_user(db, username="reviewer", password="long-test-password")
                own = create_lead(db, user_id=user_id, name="Web client", task="Web test record")
                telegram = create_lead(db, user_id=user_id, name="Bot client", task="Bot test record", source="telegram")
                order = create_order_from_lead(db, own)
                tg_order = create_order_from_lead(db, telegram)
            app = create_app(make_settings(root, database), database_path=database)
            client = app.test_client()
            authenticate_test_client(client, database, user_id)
            self.assertIn(b"Web test record", client.get("/order/my").data)
            self.assertNotIn(b"Bot test record", client.get("/order/my").data)
            self.assertEqual(client.get(f"/lead/{own}").status_code, 200)
            self.assertEqual(client.get(f"/lead/{own}/review").status_code, 404)
            self.assertEqual(client.get("/").data.count(b"/profile/GALDREN"), 3)
            with database_session(database) as db:
                db.execute("UPDATE orders SET status='done'")
                tg_data = {"order_id": tg_order, "stars": 5, "text": "Test review"}
                tg_user = SimpleNamespace(id=user_id, full_name="Test author")
                self.assertTrue(_save_telegram_review(db, tg_data, tg_user, publish=False))
                self.assertFalse(_save_telegram_review(db, tg_data, tg_user, publish=True))
            form = {"csrf_token": csrf_for(client), "stars": "5", "text": "Test review", "review_consent": "yes"}
            for _ in range(2):
                self.assertEqual(client.post(f"/lead/{own}/review", data=form).status_code, 302)
            with database_session(database) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM reviews WHERE order_id=?", (order,)).fetchone()[0], 1)

    def test_account_support_chat_and_admin_pages_render(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = root / "test.db"
            migrate_database(database)
            with database_session(database) as db:
                admin_id = create_site_user(db, username="owner_test", password="long-enough-password")
                customer_id = create_site_user(db, username="client_test", password="long-enough-password")
                db.execute("UPDATE site_users SET role='admin' WHERE id=?", (admin_id,))
                lead_id = create_lead(db, user_id=customer_id, username="client_test", name="Client", task="A sample task", source="website")
                db.execute("INSERT INTO works(caption, category, status) VALUES ('Sample', 'Design', 'published')")
                db.execute("INSERT INTO reviews(user_id, name, stars, rtext, status, created, work_consent) VALUES (?, 'Client', 5, 'Good work', 'pending', 'test', 0)", (customer_id,))
                ticket = db.execute("INSERT INTO tickets(user_id, category, subject, status, created_at, updated_at) VALUES (?, 'other', 'Help', 'open', 'test', 'test')", (customer_id,))
                ticket_id = int(ticket.lastrowid)
                db.execute("INSERT INTO ticket_msgs(ticket_id, from_admin, text, created_at) VALUES (?, 0, 'Initial question', 'test')", (ticket_id,))
                db.execute("INSERT INTO chat_msgs(user_id, from_admin, text, created_at) VALUES (?, 0, 'Hello', 'test')", (customer_id,))
            app = create_app(make_settings(root, database), database_path=database)
            app.config["TESTING"] = True

            customer = app.test_client()
            authenticate_test_client(customer, database, customer_id)
            for path in ("/me", "/me/edit", "/order/my", "/support", "/support/new", "/chat", f"/support/ticket/{ticket_id}", f"/lead/{lead_id}", "/profile/client_test"):
                response = customer.get(path)
                self.assertIn(response.status_code, (200, 302), path)
            response = customer.post("/chat/send", data={"csrf_token": "test-csrf", "text": "A test reply"})
            self.assertEqual(response.status_code, 302)
            self.assertEqual(customer.get("/chat/poll?after=0").status_code, 200)
            self.assertEqual(customer.get("/chat/unread").status_code, 200)

            admin = app.test_client()
            authenticate_test_client(admin, database, admin_id)
            for path in ("/admin", "/admin/leads", f"/admin/lead/{lead_id}", "/admin/orders", "/admin/reviews", "/admin/works", "/admin/promos", "/admin/users", "/admin/tickets", "/admin/chats", f"/chat?user_id={customer_id}"):
                response = admin.get(path)
                self.assertEqual(response.status_code, 200, path)

    def test_auth_forms_render(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = root / "test.db"
            migrate_database(database)
            app = create_app(make_settings(root, database), database_path=database)
            client = app.test_client()
            login_page = client.get("/login")
            self.assertEqual(login_page.status_code, 200)
            self.assertIn("Забыли пароль?", login_page.get_data(as_text=True))
            self.assertEqual(client.get("/register").status_code, 200)
            self.assertEqual(client.get("/password/reset").status_code, 200)

    def test_password_reset_uses_one_time_telegram_code_and_revokes_old_sessions(self):
        class FakeTelegramResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b'{"ok":true}'

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = root / "test.db"
            migrate_database(database)
            with database_session(database) as db:
                admin_id = create_site_user(db, username="GALDREN", password="old-long-password")
                db.execute("UPDATE site_users SET role='admin' WHERE id=?", (admin_id,))
            app = create_app(
                make_settings(root, database, owner_id=9001, bot_token="123456:unit-test-only-token"),
                database_path=database,
            )
            app.config["TESTING"] = True

            existing_session = app.test_client()
            authenticate_test_client(existing_session, database, admin_id)
            self.assertEqual(existing_session.get("/admin").status_code, 200)

            client = app.test_client()
            client.get("/password/reset")
            request_csrf = csrf_for(client)
            with patch("galdren.web.accounts.urllib.request.urlopen", return_value=FakeTelegramResponse()) as send_message:
                requested = client.post("/password/reset", data={
                    "csrf_token": request_csrf, "action": "request", "username": "galdren",
                })
                self.assertEqual(requested.status_code, 200)
                self.assertIn("код отправлен владельцу в Telegram", requested.get_data(as_text=True))
                send_message.assert_called_once()
                request = send_message.call_args.args[0]
                telegram_text = urllib.parse.parse_qs(request.data.decode("utf-8"))["text"][0]
                code = re.search(r"\b([0-9]{8})\b", telegram_text).group(1)

                wrong_code = "00000000" if code != "00000000" else "00000001"
                rejected_code = client.post("/password/reset", data={
                    "csrf_token": csrf_for(client), "action": "reset", "username": "GALDREN",
                    "code": wrong_code, "password": "new-long-password-2026",
                    "password_confirm": "new-long-password-2026",
                })
                self.assertEqual(rejected_code.status_code, 400)

                unknown = app.test_client()
                unknown.get("/password/reset")
                unknown_response = unknown.post("/password/reset", data={
                    "csrf_token": csrf_for(unknown), "action": "request", "username": "missing_account",
                })
                self.assertEqual(unknown_response.status_code, 200)
                self.assertIn("код отправлен владельцу в Telegram", unknown_response.get_data(as_text=True))
                self.assertEqual(send_message.call_count, 1)

            reset = client.post("/password/reset", data={
                "csrf_token": csrf_for(client), "action": "reset", "username": "GALDREN",
                "code": code, "password": "new-long-password-2026", "password_confirm": "new-long-password-2026",
            })
            self.assertEqual(reset.status_code, 302)
            self.assertEqual(existing_session.get("/admin").status_code, 403)

            client.get("/login")
            login_csrf = csrf_for(client)
            old_login = client.post("/login", data={
                "csrf_token": login_csrf, "username": "GALDREN", "password": "old-long-password",
            })
            self.assertEqual(old_login.status_code, 401)
            new_login = client.post("/login", data={
                "csrf_token": login_csrf, "username": "GALDREN", "password": "new-long-password-2026",
            })
            self.assertEqual(new_login.status_code, 302)
            self.assertEqual(client.get("/admin").status_code, 200)
            with database_session(database) as db:
                reset_code = db.execute(
                    "SELECT token_hash, attempts, used_at FROM password_reset_codes WHERE user_id=? ORDER BY id DESC LIMIT 1",
                    (admin_id,),
                ).fetchone()
                self.assertEqual(len(reset_code["token_hash"]), 64)
                self.assertNotEqual(reset_code["token_hash"], code)
                self.assertEqual(reset_code["attempts"], 1)
                self.assertIsNotNone(reset_code["used_at"])

    def test_recovery_rejects_expired_locked_and_superseded_codes(self):
        for scenario in ("expired", "locked", "superseded", "delivery-failed"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                database = root / "test.db"
                migrate_database(database)
                with database_session(database) as db:
                    uid = create_site_user(db, username="GALDREN", password="old-long-test-password")
                    db.execute("UPDATE site_users SET role='admin' WHERE id=?", (uid,))
                settings = make_settings(root, database, owner_id=9001, bot_token="123456:unit-test-only-token")
                client = create_app(settings).test_client()
                client.get("/password/reset")
                with patch("galdren.web.accounts._send_password_reset_code", return_value=scenario != "delivery-failed"):
                    with patch("galdren.web.accounts.secrets.randbelow", side_effect=[12345678, 98765432]):
                        for _ in range(2 if scenario == "superseded" else 1):
                            self.assertEqual(client.post("/password/reset", data={
                                "action": "request", "username": "GALDREN", "csrf_token": csrf_for(client),
                            }).status_code, 200)
                with database_session(database) as db:
                    if scenario == "expired":
                        db.execute("UPDATE password_reset_codes SET expires_at='2000-01-01T00:00:00+00:00'")
                    elif scenario == "locked":
                        db.execute("UPDATE password_reset_codes SET attempts=5")
                password = "new-long-test-password"
                self.assertEqual(client.post("/password/reset", data={
                    "action": "reset", "username": "GALDREN", "csrf_token": csrf_for(client),
                    "code": "12345678", "password": password, "password_confirm": password,
                }).status_code, 400)
                self.assertEqual(client.post("/login", data={
                    "username": "GALDREN", "password": "old-long-test-password", "csrf_token": csrf_for(client),
                }).status_code, 302)

    def test_telegram_menu_admin_and_my_orders(self):
        async def exercise(settings):
            customer = SimpleNamespace(id=9002, full_name="Test Client", username="testclient")
            owner = SimpleNamespace(id=9001, full_name="Test Owner", username="testowner")
            message = SimpleNamespace(from_user=customer, answer=AsyncMock(), answer_photo=AsyncMock(),
                                      photo=[object()], edit_caption=AsyncMock(), edit_text=AsyncMock())
            await start(message, SimpleNamespace(clear=AsyncMock()), settings)
            self.assertIn("GALDREN UNIVERSE", message.answer_photo.call_args.kwargs["caption"])
            self.assertTrue(Path(message.answer_photo.call_args.args[0].path).is_file())
            self.assertNotIn(
                "menu:cabinet",
                [button.callback_data for row in message.answer_photo.call_args.kwargs["reply_markup"].inline_keyboard for button in row],
            )
            callback = SimpleNamespace(from_user=customer, message=message, answer=AsyncMock())
            await menu_faq(callback)
            self.assertIn("Частые вопросы", message.edit_caption.call_args.kwargs["caption"])
            await menu_main(callback, settings)
            self.assertIn("GALDREN UNIVERSE", message.edit_caption.call_args.kwargs["caption"])
            message.photo = []
            await menu_faq(callback)
            self.assertIn("Частые вопросы", message.edit_text.call_args.args[0])
            message.answer_photo.side_effect = OSError("test missing image")
            await start(message, SimpleNamespace(clear=AsyncMock()), settings)
            self.assertIn("GALDREN UNIVERSE", message.answer.call_args.args[0])
            await admin_command(message, settings)
            self.assertIn("только владельцу", message.answer.call_args.args[0])
            await my_orders(message, settings)
            self.assertIn("Telegram service", message.answer.call_args.args[0])
            self.assertNotIn("Website service", message.answer.call_args.args[0])
            message.from_user = owner
            await admin_command(message, settings)
            self.assertIn("/leads", message.answer.call_args.args[0])

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = root / "test.db"
            migrate_database(database)
            with database_session(database) as db:
                for source in ("website", "telegram"):
                    create_lead(db, user_id=9002, name="Test Client", task="Synthetic task",
                                source=source, service=source.capitalize() + " service")
            asyncio.run(exercise(make_settings(root, database, owner_id=9001)))

    def test_chat_and_ticket_images_are_private_to_their_account(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = root / "test.db"
            migrate_database(database)
            with database_session(database) as db:
                owner_id = create_site_user(db, username="image_owner", password="long-enough-password")
                other_id = create_site_user(db, username="image_other", password="long-enough-password")
            app = create_app(make_settings(root, database), database_path=database)
            app.config["TESTING"] = True
            owner = app.test_client()
            other = app.test_client()
            for client, account_id in ((owner, owner_id), (other, other_id)):
                authenticate_test_client(client, database, account_id, f"csrf-{account_id}")
            fake_png = b"\x89PNG\r\n\x1a\n" + b"test-image-payload"
            chat_post = owner.post("/chat/send", data={
                "csrf_token": f"csrf-{owner_id}", "text": "", "file": (io.BytesIO(fake_png), "note.png")
            }, content_type="multipart/form-data")
            self.assertEqual(chat_post.status_code, 302)
            poll = owner.get("/chat/poll?after=0").get_json()
            chat_file_url = poll["messages"][0]["file_url"]
            chat_file_response = owner.get(chat_file_url)
            self.assertEqual(chat_file_response.status_code, 200)
            chat_file_response.close()
            denied_chat_file = other.get(chat_file_url)
            self.assertEqual(denied_chat_file.status_code, 404)
            denied_chat_file.close()

            ticket_post = owner.post("/support/new", data={
                "csrf_token": f"csrf-{owner_id}", "subject": "Image attachment", "category": "other",
                "text": "", "file": (io.BytesIO(fake_png), "ticket.png")
            }, content_type="multipart/form-data")
            self.assertEqual(ticket_post.status_code, 302)
            ticket_file = ticket_post.headers["Location"].rsplit("/", 1)[-1]
            with database_session(database) as db:
                stored_file = db.execute("SELECT file FROM ticket_msgs WHERE ticket_id = ?", (ticket_file,)).fetchone()[0]
            private_url = f"/support/file/{stored_file}"
            ticket_file_response = owner.get(private_url)
            self.assertEqual(ticket_file_response.status_code, 200)
            ticket_file_response.close()
            denied_ticket_file = other.get(private_url)
            self.assertEqual(denied_ticket_file.status_code, 404)
            denied_ticket_file.close()

    def test_telegram_owner_check_fails_closed(self):
        user = SimpleNamespace(from_user=SimpleNamespace(id=42))
        configured = make_settings(Path("."), Path("test.db"), owner_id=42)
        unconfigured = make_settings(Path("."), Path("test.db"), owner_id=None)
        self.assertTrue(_owner(user, configured))
        self.assertFalse(_owner(user, unconfigured))
        self.assertFalse(_owner(SimpleNamespace(from_user=SimpleNamespace(id=43)), configured))

    def test_owner_order_parsers_validate_money_and_deadlines(self):
        self.assertEqual(_parse_price("1 250,50 ₽"), 1250.5)
        self.assertEqual(_parse_deadline("нет"), None)
        self.assertEqual(_parse_deadline("2"), date.today() + timedelta(days=2))
        self.assertEqual(
            _parse_manual_order("Синтетический клиент; Тестовая задача; 5000; без срока"),
            ("Синтетический клиент", "Тестовая задача", 5000.0, None),
        )
        with self.assertRaises(ValueError):
            _parse_price("не число")
        with self.assertRaises(ValueError):
            _parse_deadline("31.02.2027")

    def test_promo_audience_requires_opt_in_and_broadcast_claim_is_idempotent(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = root / "test.db"
            migrate_database(database)
            with database_session(database) as db:
                db.executemany(
                    "INSERT INTO users(user_id,name,username,joined,marketing_opt_in) VALUES (?,?,?,'test',?)",
                    [
                        (101, "Cold subscriber", "cold", 1),
                        (202, "Opted out", "out", 0),
                        (303, "Client subscriber", "client", 1),
                        (404, "Website lead subscriber", "website", 1),
                        (900, "Owner", "owner", 1),
                    ],
                )
                db.execute(
                    "INSERT INTO leads(user_id,name,task,status,source) VALUES (303,'Client','Synthetic','new','telegram')"
                )
                db.execute(
                    "INSERT INTO leads(user_id,name,task,status,source) VALUES (404,'Website client','Synthetic','new','website')"
                )
                db.execute("INSERT INTO promos(code,percent,used_count,created) VALUES ('NEWS10',10,0,'test')")
                self.assertEqual(_promo_recipient_count(db, "NEWS10", "all", 900), 3)
                self.assertEqual(_promo_recipient_count(db, "NEWS10", "clients", 900), 1)
                cold = _promo_recipients(db, "NEWS10", "cold", 900)
                self.assertEqual([row["user_id"] for row in cold], [101, 404])
                opt_out_user = SimpleNamespace(id=202, full_name="Opted out", username="out")
                _set_marketing_opt_in(db, opt_out_user, True)
                self.assertEqual(_promo_recipient_count(db, "NEWS10", "all", 900), 4)
                _set_marketing_opt_in(db, opt_out_user, False)
                self.assertEqual(_promo_recipient_count(db, "NEWS10", "all", 900), 3)
                campaign_id = _create_promo_broadcast(db, "NEWS10", "all", 900)
                campaign, recipients = _claim_promo_broadcast(db, campaign_id, 900)
                self.assertEqual(campaign["audience"], "all")
                self.assertEqual([row["user_id"] for row in recipients], [101, 303, 404])
                duplicate, duplicate_recipients = _claim_promo_broadcast(db, campaign_id, 900)
                self.assertIsNone(duplicate)
                self.assertEqual(duplicate_recipients, [])
                self.assertEqual(_promo_recipient_count(db, "NEWS10", "all", 900), 0)
                statuses = db.execute("SELECT DISTINCT status FROM promo_users WHERE code='NEWS10'").fetchall()
                self.assertEqual([row[0] for row in statuses], ["sending"])

    def test_confirmed_promo_broadcast_sends_only_to_opted_in_users(self):
        class FakeMessage:
            def __init__(self):
                self.edits = []
                self.answers = []

            async def edit_text(self, text):
                self.edits.append(text)

            async def answer(self, text):
                self.answers.append(text)

        class FakeCallback:
            def __init__(self, data, user_id):
                self.data = data
                self.from_user = SimpleNamespace(id=user_id)
                self.message = FakeMessage()
                self.answers = []

            async def answer(self, text="", show_alert=False):
                self.answers.append((text, show_alert))

        class FakeBot:
            def __init__(self):
                self.sent_to = []

            async def send_message(self, user_id, text):
                self.sent_to.append(user_id)

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = root / "test.db"
            migrate_database(database)
            with database_session(database) as db:
                db.executemany(
                    "INSERT INTO users(user_id,name,username,joined,marketing_opt_in) VALUES (?,?,?,'test',?)",
                    [(101, "Consented", "yes", 1), (102, "No consent", "no", 0)],
                )
                db.execute("INSERT INTO promos(code,percent,used_count,created) VALUES ('SAFE10',10,0,'test')")
                campaign_id = _create_promo_broadcast(db, "SAFE10", "all", 900)
            settings = make_settings(root, database, owner_id=900)
            callback = FakeCallback(f"notifygo:{campaign_id}", 900)
            bot = FakeBot()
            asyncio.run(confirm_promo_broadcast(callback, settings, bot))
            self.assertEqual(bot.sent_to, [101])
            self.assertTrue(any("Отправлено: 1" in text for text in callback.message.answers))
            with database_session(database) as db:
                campaign_status, sent = db.execute(
                    "SELECT status,sent FROM promo_broadcasts WHERE id=?", (campaign_id,)
                ).fetchone()
                self.assertEqual((campaign_status, sent), ("completed", 1))
                statuses = db.execute("SELECT user_id,status FROM promo_users WHERE code='SAFE10' ORDER BY user_id").fetchall()
                self.assertEqual([tuple(row) for row in statuses], [(101, "given")])
            repeated_callback = FakeCallback(f"notifygo:{campaign_id}", 900)
            repeated_bot = FakeBot()
            asyncio.run(confirm_promo_broadcast(repeated_callback, settings, repeated_bot))
            self.assertEqual(repeated_bot.sent_to, [])

    def test_admin_preserves_partial_payment_amount(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = root / "test.db"
            migrate_database(database)
            with database_session(database) as db:
                admin_id = create_site_user(db, username="payment_owner", password="long-enough-password")
                db.execute("UPDATE site_users SET role='admin' WHERE id=?", (admin_id,))
                order_id = db.execute(
                    "INSERT INTO orders(client, task, price, paid, status) VALUES ('Synthetic', 'Test order', '5000', 1200, 'active')"
                ).lastrowid
            app = create_app(make_settings(root, database), database_path=database)
            app.config["TESTING"] = True
            client = app.test_client()
            authenticate_test_client(client, database, admin_id, "payment-csrf")
            bad = client.post(
                f"/admin/order/{order_id}",
                data={"csrf_token": "payment-csrf", "status": "active", "paid": "not-a-number"},
            )
            self.assertEqual(bad.status_code, 400)
            saved = client.post(
                f"/admin/order/{order_id}",
                data={
                    "csrf_token": "payment-csrf", "status": "active", "stage": "design",
                    "price": "5000", "paid": "2500,50",
                },
            )
            self.assertEqual(saved.status_code, 302)
            with database_session(database) as db:
                self.assertEqual(db.execute("SELECT paid FROM orders WHERE id=?", (order_id,)).fetchone()[0], 2500.5)

    def test_admin_review_consent_and_lead_acceptance_guards(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = root / "test.db"
            migrate_database(database)
            with database_session(database) as db:
                admin_id = create_site_user(db, username="owner_guard", password="long-enough-password")
                db.execute("UPDATE site_users SET role='admin' WHERE id=?", (admin_id,))
                review_id = db.execute(
                    "INSERT INTO reviews(user_id, name, stars, rtext, status, created, pub_format) "
                    "VALUES (?, 'Client', 5, 'Synthetic review', 'pending', 'test', NULL)",
                    (admin_id,),
                ).lastrowid
                accepted_lead = create_lead(
                    db, user_id=987654, name="Website client", task="Synthetic website task", source="website"
                )
                archived_lead = create_lead(
                    db, user_id=987655, name="Archived client", task="Synthetic archived task", source="website"
                )
                db.execute("UPDATE leads SET status='archived' WHERE id=?", (archived_lead,))
            app = create_app(make_settings(root, database), database_path=database)
            app.config["TESTING"] = True
            client = app.test_client()
            authenticate_test_client(client, database, admin_id, "admin-guard-csrf")

            denied_publish = client.post(
                f"/admin/review/{review_id}",
                data={"csrf_token": "admin-guard-csrf", "status": "published"},
            )
            self.assertEqual(denied_publish.status_code, 409)
            with database_session(database) as db:
                self.assertEqual(db.execute("SELECT status FROM reviews WHERE id=?", (review_id,)).fetchone()[0], "pending")
                db.execute("UPDATE reviews SET pub_format='text' WHERE id=?", (review_id,))

            published = client.post(
                f"/admin/review/{review_id}",
                data={"csrf_token": "admin-guard-csrf", "status": "published"},
            )
            self.assertEqual(published.status_code, 302)
            rejected_by_alias = client.post(
                f"/admin/review/{review_id}/hide",
                data={"csrf_token": "admin-guard-csrf"},
            )
            self.assertEqual(rejected_by_alias.status_code, 302)
            soft_deleted = client.post(
                f"/admin/review/{review_id}/delete",
                data={"csrf_token": "admin-guard-csrf"},
            )
            self.assertEqual(soft_deleted.status_code, 302)
            accepted = client.post(
                f"/admin/lead/{accepted_lead}/status",
                data={"csrf_token": "admin-guard-csrf", "status": "accepted"},
            )
            self.assertEqual(accepted.status_code, 302)
            refused_archived = client.post(
                f"/admin/lead/{archived_lead}/status",
                data={"csrf_token": "admin-guard-csrf", "status": "accepted"},
            )
            self.assertEqual(refused_archived.status_code, 400)
            with database_session(database) as db:
                order = db.execute("SELECT lead_user FROM orders WHERE id=(SELECT order_id FROM leads WHERE id=?)", (accepted_lead,)).fetchone()
                self.assertIsNotNone(order)
                self.assertIsNone(order["lead_user"])
                self.assertIsNone(db.execute("SELECT order_id FROM leads WHERE id=?", (archived_lead,)).fetchone()[0])
                self.assertEqual(db.execute("SELECT status FROM reviews WHERE id=?", (review_id,)).fetchone()[0], "rejected")

    def test_csrf_validation_handles_non_ascii_form_values(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            database = root / "test.db"
            migrate_database(database)
            client = create_app(make_settings(root, database)).test_client()
            client.get("/login")
            self.assertEqual(client.post("/login", data={"csrf_token": "\u0436"}).status_code, 400)

    def test_final_release_input_and_portfolio_regressions(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            database = root / "test.db"
            migrate_database(database)
            with database_session(database) as db:
                admin = create_site_user(db, username="release_admin", password="temporary-password")
                db.execute("UPDATE site_users SET role='admin' WHERE id=?", (admin,))
                lead = create_lead(db, user_id=0, name="Guest", task="Synthetic release task")
                work = db.execute(
                    "INSERT INTO works(caption, category, status, file_id) "
                    "VALUES ('Sample work', 'Published category', 'published', 'fixture')"
                ).lastrowid
                db.execute("INSERT INTO works(category, status) VALUES ('Hidden category', 'draft')")
            app = create_app(make_settings(root, database))
            client = app.test_client()
            authenticate_test_client(client, database, admin)
            for path in ("/", "/works", "/profile/GALDREN", f"/work/{work}", "/search?q=Sample"):
                self.assertIn(f"/workimg/{work}".encode(), client.get(path).data, path)
            self.assertNotIn(b"Hidden category", client.get("/works").data)
            csrf = csrf_for(client)
            self.assertEqual(client.post("/chat/send", json=["invalid"], headers={"X-CSRF-Token": csrf}).status_code, 400)
            self.assertEqual(client.get("/chat/poll?user_id=1&after=999999999999999999999").status_code, 400)
            for note in ("First", "Second"):
                response = client.post(f"/admin/lead/{lead}/note", data={
                    "csrf_token": csrf, "status": "accepted", "note": note,
                })
                self.assertEqual(response.status_code, 302)
            with database_session(database) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT admin_note FROM leads WHERE id=?", (lead,)).fetchone()[0], "Second")

    def test_admin_can_add_archive_and_restore_work_without_deleting_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = root / "test.db"
            migrate_database(database)
            with database_session(database) as db:
                admin_id = create_site_user(db, username="portfolio_owner", password="long-enough-password")
                db.execute("UPDATE site_users SET role='admin' WHERE id=?", (admin_id,))
            app = create_app(make_settings(root, database), database_path=database)
            app.config["TESTING"] = True
            client = app.test_client()
            visitor = app.test_client()
            authenticate_test_client(client, database, admin_id, "portfolio-csrf")
            self.assertEqual(client.get("/admin/work/new").status_code, 200)
            fake_png = b"\x89PNG\r\n\x1a\n" + b"portfolio-test-image"
            response = client.post(
                "/admin/work/new",
                data={
                    "csrf_token": "portfolio-csrf",
                    "caption": "Synthetic portfolio item",
                    "category": "Identity",
                    "image": (io.BytesIO(fake_png), "portfolio.png"),
                },
                content_type="multipart/form-data",
            )
            self.assertEqual(response.status_code, 302)
            with database_session(database) as db:
                work = db.execute("SELECT id, status, local_file FROM works").fetchone()
            self.assertEqual(work["status"], "published")
            saved_path = root / "uploads" / work["local_file"]
            self.assertTrue(saved_path.is_file())
            self.assertEqual(client.get(f"/admin/work/{work['id']}").status_code, 200)
            image_response = visitor.get(f"/workimg/{work['id']}")
            self.assertEqual(image_response.status_code, 200)
            image_response.close()

            hidden = client.post(
                f"/admin/work/{work['id']}",
                data={"csrf_token": "portfolio-csrf", "caption": "Updated synthetic item", "category": "Identity", "status": "hidden"},
            )
            self.assertEqual(hidden.status_code, 302)
            with database_session(database) as db:
                updated = db.execute("SELECT caption, status FROM works WHERE id=?", (work["id"],)).fetchone()
                self.assertEqual(tuple(updated), ("Updated synthetic item", "hidden"))
            hidden_image = visitor.get(f"/workimg/{work['id']}")
            self.assertEqual(hidden_image.status_code, 404)
            hidden_image.close()

            archived = client.post(
                f"/admin/work/{work['id']}/delete",
                data={"csrf_token": "portfolio-csrf", "confirm": "yes"},
            )
            self.assertEqual(archived.status_code, 302)
            self.assertTrue(saved_path.is_file())
            hidden_image = visitor.get(f"/workimg/{work['id']}")
            self.assertEqual(hidden_image.status_code, 404)
            hidden_image.close()
            restored = client.post(f"/admin/work/{work['id']}/toggle", data={"csrf_token": "portfolio-csrf"})
            self.assertEqual(restored.status_code, 302)
            restored_image = visitor.get(f"/workimg/{work['id']}")
            self.assertEqual(restored_image.status_code, 200)
            restored_image.close()
            self.assertEqual(client.get(f"/admin/chat/{admin_id}").status_code, 302)
            reply = client.post(
                f"/admin/chat/{admin_id}",
                data={"csrf_token": "portfolio-csrf", "text": "Synthetic admin reply"},
            )
            self.assertEqual(reply.status_code, 302)
            with database_session(database) as db:
                chat = db.execute(
                    "SELECT text, from_admin FROM chat_msgs WHERE user_id=? ORDER BY id DESC LIMIT 1",
                    (admin_id,),
                ).fetchone()
                self.assertEqual(tuple(chat), ("Synthetic admin reply", 1))


if __name__ == "__main__":
    unittest.main()
