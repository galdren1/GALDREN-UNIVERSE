"""aiogram application factory; the bot and web service share one SQLite file."""

from __future__ import annotations

import asyncio

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage

from galdren.settings import Settings, load_settings, require_bot_token
from galdren.telegram.router import reminders_loop, router


def create_dispatcher(settings: Settings | None = None) -> tuple[Bot, Dispatcher]:
    cfg = settings or load_settings()
    bot = Bot(token=require_bot_token(cfg))
    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.include_router(router)
    dispatcher["settings"] = cfg
    return bot, dispatcher


async def main() -> None:
    settings = load_settings()
    bot, dispatcher = create_dispatcher(settings)
    reminders = asyncio.create_task(reminders_loop(bot, settings))
    try:
        await dispatcher.start_polling(bot, allowed_updates=dispatcher.resolve_used_update_types())
    finally:
        reminders.cancel()
        await asyncio.gather(reminders, return_exceptions=True)
