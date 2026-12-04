"""Compatibility exports; new code should use galdren.settings.load_settings."""

from galdren.settings import PROJECT_ROOT as BASE_DIR, load_settings, require_bot_token

_settings = load_settings()
BOT_TOKEN = _settings.bot_token or ""
OWNER_ID = _settings.owner_id or 0
DATABASE_PATH = str(_settings.database_path)

__all__ = ["BASE_DIR", "BOT_TOKEN", "DATABASE_PATH", "OWNER_ID", "load_settings", "require_bot_token"]
