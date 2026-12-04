"""Centralized, secret-safe application settings."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _read_dotenv(path: Path) -> None:
    """Load a small .env subset without overriding the process environment."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if not key or key in os.environ:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ[key] = value


@dataclass(frozen=True)
class Settings:
    database_path: Path
    secret_key: str
    bot_token: str | None
    owner_id: int | None
    upload_dir: Path
    backup_dir: Path
    environment: str
    public_base_url: str

    @property
    def production(self) -> bool:
        return self.environment == "production"


def load_settings(*, dotenv_path: Path | None = None) -> Settings:
    _read_dotenv(dotenv_path or PROJECT_ROOT / ".env")
    database_path = Path(os.getenv("DATABASE_PATH", str(PROJECT_ROOT / "orders.db")))
    if not database_path.is_absolute():
        database_path = PROJECT_ROOT / database_path
    upload_dir = Path(os.getenv("UPLOAD_DIR", str(PROJECT_ROOT / "instance" / "uploads")))
    if not upload_dir.is_absolute():
        upload_dir = PROJECT_ROOT / upload_dir
    backup_dir = Path(os.getenv("BACKUP_DIR", str(PROJECT_ROOT / "instance" / "backups")))
    if not backup_dir.is_absolute():
        backup_dir = PROJECT_ROOT / backup_dir
    raw_owner = os.getenv("OWNER_ID", "").strip()
    if raw_owner and not raw_owner.isdecimal():
        raise ValueError("OWNER_ID must be a positive numeric Telegram user ID")
    owner_id = int(raw_owner) if raw_owner else None
    if owner_id is not None and owner_id <= 0:
        raise ValueError("OWNER_ID must be a positive numeric Telegram user ID")
    environment = os.getenv("GALDREN_ENV", "development").strip().lower()
    secret_key = os.getenv("FLASK_SECRET_KEY", "")
    if not secret_key:
        if environment == "production":
            raise ValueError("FLASK_SECRET_KEY must be configured in production")
        secret_key = secrets.token_urlsafe(48)
    return Settings(
        database_path=database_path.resolve(),
        secret_key=secret_key,
        bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip() or None,
        owner_id=owner_id,
        upload_dir=upload_dir.resolve(),
        backup_dir=backup_dir.resolve(),
        environment=environment,
        public_base_url=os.getenv("PUBLIC_BASE_URL", "http://localhost:5000").rstrip("/"),
    )


def require_bot_token(settings: Settings | None = None) -> str:
    token = (settings or load_settings()).bot_token
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is required to start the Telegram bot")
    return token
