"""Customer order flow and owner-only order tools."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from galdren.backup import backup_database
from galdren.db import database_session, transaction
from galdren.security import now_iso
from galdren.services import create_lead, create_order_from_lead, update_lead_status, validate_promo
from galdren.settings import Settings

router = Router(name="galdren")
log = logging.getLogger(__name__)
PROMO_AUDIENCES = {"all", "clients", "cold"}
MAX_PROMO_BROADCAST = 100
WELCOME_BANNER = Path(__file__).with_name("assets") / "tidal-welcome.jpg"
WELCOME_TEXT = (
    "GALDREN UNIVERSE\n"
    "Айдентика, сайты и цифровые продукты.\n\n"
    "Расскажите о проекте или проверьте статус заявки."
)


class OrderForm(StatesGroup):
    name = State()
    service = State()
    task = State()
    budget = State()
    promo = State()


class ReviewForm(StatesGroup):
    order_id = State()
    stars = State()
    text = State()
    consent = State()
    work_consent = State()


class WorkForm(StatesGroup):
    photo = State()
    caption = State()
    category = State()


class ManualOrderForm(StatesGroup):
    input = State()


class EditOrderForm(StatesGroup):
    value = State()


def _owner(message_or_callback, settings: Settings) -> bool:
    user = message_or_callback.from_user
    return bool(settings.owner_id and user and user.id == settings.owner_id)


def _parse_price(text: str) -> float:
    value = text.strip().lower().replace("\u00a0", "").replace(" ", "").replace(",", ".").replace("₽", "")
    value = re.sub(r"(руб|rub|р)\.?$", "", value)
    if not re.fullmatch(r"\d+(?:\.\d{1,2})?", value):
        raise ValueError("Укажите сумму числом, например 5000 или 5000,50.")
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("Некорректная сумма.") from exc
    if not amount.is_finite() or amount < 0 or amount > Decimal("1000000000"):
        raise ValueError("Сумма должна быть от 0 до 1 000 000 000.")
    return float(amount)


def _parse_deadline(text: str) -> date | None:
    value = text.strip().lower().replace("ё", "е")
    today = date.today()
    if value in {"", "нет", "-", "без срока", "бесконечно"}:
        return None
    if value == "сегодня":
        return today
    if value == "завтра":
        return today + timedelta(days=1)
    if value == "послезавтра":
        return today + timedelta(days=2)
    relative = re.fullmatch(r"через\s+(\d+)\s*(д|дн|дня|дней|н|нед|неделю|недели|недель)", value)
    if relative:
        count = int(relative.group(1))
        if count > 36500:
            raise ValueError("Срок не может быть больше 100 лет.")
        unit = relative.group(2)
        return today + timedelta(days=count * (7 if unit.startswith("н") else 1))
    if value.isdigit():
        count = int(value)
        if count > 36500:
            raise ValueError("Срок не может быть больше 100 лет.")
        return today + timedelta(days=count)
    calendar_date = re.fullmatch(r"(\d{1,2})[.\-/](\d{1,2})(?:[.\-/](\d{2,4}))?", value)
    if calendar_date:
        day, month = int(calendar_date.group(1)), int(calendar_date.group(2))
        year_text = calendar_date.group(3)
        year = int(year_text) if year_text else today.year
        if year < 100:
            year += 2000
        try:
            parsed = date(year, month, day)
        except ValueError as exc:
            raise ValueError("Укажите корректную дату.") from exc
        if year_text is None and parsed < today:
            try:
                parsed = date(year + 1, month, day)
            except ValueError as exc:
                raise ValueError("Укажите корректную дату.") from exc
        return parsed
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Срок: число дней, «завтра», ДД.ММ или ГГГГ-ММ-ДД.") from exc


def _parse_manual_order(text: str) -> tuple[str, str, float, date | None]:
    parts = [part.strip() for part in text.split(";")]
    if len(parts) != 4:
        raise ValueError("Нужно четыре части через точку с запятой: имя; задача; цена; срок.")
    client, task, price_text, deadline_text = parts
    if not client or len(client) > 120 or not task or len(task) > 4000:
        raise ValueError("Имя должно быть до 120 символов, задача — до 4000.")
    return client, task, _parse_price(price_text), _parse_deadline(deadline_text)


def _db(settings: Settings):
    return database_session(settings.database_path, settings=settings)


def _setting(connection, key: str, default: str = "") -> str:
    row = connection.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row and row["value"] is not None else default


def _set_setting(connection, key: str, value: str) -> None:
    connection.execute(
        "INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def _set_marketing_opt_in(connection, user, enabled: bool) -> None:
    user_id = int(user.id)
    name = (getattr(user, "full_name", "") or "")[:120]
    username = (getattr(user, "username", "") or "")[:64]
    if enabled:
        connection.execute(
            "INSERT INTO users(user_id, name, username, joined, marketing_opt_in, marketing_opt_in_at, marketing_opt_out_at) "
            "VALUES (?, ?, ?, ?, 1, ?, NULL) ON CONFLICT(user_id) DO UPDATE SET "
            "name=excluded.name, username=excluded.username, marketing_opt_in=1, "
            "marketing_opt_in_at=excluded.marketing_opt_in_at, marketing_opt_out_at=NULL",
            (user_id, name, username, now_iso(), now_iso()),
        )
    else:
        connection.execute(
            "INSERT INTO users(user_id, name, username, joined, marketing_opt_in, marketing_opt_out_at) "
            "VALUES (?, ?, ?, ?, 0, ?) ON CONFLICT(user_id) DO UPDATE SET "
            "name=excluded.name, username=excluded.username, marketing_opt_in=0, "
            "marketing_opt_out_at=excluded.marketing_opt_out_at",
            (user_id, name, username, now_iso(), now_iso()),
        )


def _promo_recipient_count(connection, code: str, audience: str, owner_id: int) -> int:
    filters = ""
    params: list[object] = [owner_id, code]
    has_client_lead = (
        "EXISTS (SELECT 1 FROM leads l WHERE l.user_id=u.user_id "
        "AND lower(coalesce(l.source,'')) IN ('telegram','bot'))"
    )
    if audience == "clients":
        filters = f" AND {has_client_lead}"
    elif audience == "cold":
        filters = f" AND NOT {has_client_lead}"
    row = connection.execute(
        "SELECT COUNT(*) FROM users u WHERE u.marketing_opt_in=1 AND u.user_id != ? "
        "AND NOT EXISTS (SELECT 1 FROM promo_users pu WHERE upper(pu.code)=upper(?) "
        "AND pu.user_id=u.user_id AND pu.status IN ('given','used','sending'))" + filters,
        params,
    ).fetchone()
    return int(row[0])


def _promo_recipients(connection, code: str, audience: str, owner_id: int, *, limit: int = MAX_PROMO_BROADCAST):
    filters = ""
    params: list[object] = [owner_id, code]
    has_client_lead = (
        "EXISTS (SELECT 1 FROM leads l WHERE l.user_id=u.user_id "
        "AND lower(coalesce(l.source,'')) IN ('telegram','bot'))"
    )
    if audience == "clients":
        filters = f" AND {has_client_lead}"
    elif audience == "cold":
        filters = f" AND NOT {has_client_lead}"
    params.append(limit)
    return connection.execute(
        "SELECT u.user_id, u.name FROM users u WHERE u.marketing_opt_in=1 AND u.user_id != ? "
        "AND NOT EXISTS (SELECT 1 FROM promo_users pu WHERE upper(pu.code)=upper(?) "
        "AND pu.user_id=u.user_id AND pu.status IN ('given','used','sending'))" + filters +
        " ORDER BY u.user_id LIMIT ?",
        params,
    ).fetchall()


def _create_promo_broadcast(connection, code: str, audience: str, owner_id: int) -> int:
    cursor = connection.execute(
        "INSERT INTO promo_broadcasts(code, audience, requested_by, status, created_at) "
        "VALUES (?, ?, ?, 'pending', ?)",
        (code, audience, owner_id, now_iso()),
    )
    return int(cursor.lastrowid)


def _claim_promo_broadcast(connection, broadcast_id: int, owner_id: int):
    connection.execute("BEGIN IMMEDIATE")
    try:
        campaign = connection.execute(
            "SELECT id, code, audience FROM promo_broadcasts "
            "WHERE id=? AND requested_by=? AND status='pending'",
            (broadcast_id, owner_id),
        ).fetchone()
        if campaign is None:
            connection.rollback()
            return None, []
        connection.execute(
            "UPDATE promo_broadcasts SET status='sending' WHERE id=? AND status='pending'",
            (broadcast_id,),
        )
        recipients = _promo_recipients(connection, campaign["code"], campaign["audience"], owner_id)
        claimed = []
        for recipient in recipients:
            user_id = int(recipient["user_id"])
            updated = connection.execute(
                "UPDATE promo_users SET status='sending', used_at=? WHERE upper(code)=upper(?) "
                "AND user_id=? AND status NOT IN ('given','used','sending')",
                (now_iso(), campaign["code"], user_id),
            )
            if updated.rowcount == 0:
                connection.execute(
                    "INSERT INTO promo_users(code,user_id,status,used_at) VALUES (?,?,'sending',?)",
                    (campaign["code"], user_id, now_iso()),
                )
            claimed.append(recipient)
        connection.commit()
        return campaign, claimed
    except Exception:
        connection.rollback()
        raise


def _service_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Веб-дизайн", callback_data="order:service:Веб-дизайн")],
        [InlineKeyboardButton(text="Разработка сайта", callback_data="order:service:Разработка сайта")],
        [InlineKeyboardButton(text="Графика и айдентика", callback_data="order:service:Графика и айдентика")],
        [InlineKeyboardButton(text="Другое", callback_data="order:service:Другое")],
    ])


def _main_menu_keyboard(settings: Settings, owner: bool = False, subscribed: bool = False) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="Обсудить проект", callback_data="menu:order", style="primary")],
        [
            InlineKeyboardButton(text="Мои заявки", callback_data="menu:myleads"),
            InlineKeyboardButton(text="Вопросы", callback_data="menu:faq"),
        ],
        [
            InlineKeyboardButton(text="Портфолио", url=f"{settings.public_base_url}/works"),
            InlineKeyboardButton(text="Поддержка", url=f"{settings.public_base_url}/support"),
        ],
        [InlineKeyboardButton(
            text="Отписаться от новостей" if subscribed else "Получать промокоды и новости",
            callback_data="menu:unsubscribe" if subscribed else "menu:subscribe",
        )],
        [InlineKeyboardButton(text="Сайт GALDREN UNIVERSE", url=settings.public_base_url)],
    ]
    if owner:
        rows.insert(2, [InlineKeyboardButton(text="Кабинет владельца", callback_data="menu:cabinet")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _edit_menu(message: Message, text: str, *, reply_markup: InlineKeyboardMarkup) -> None:
    try:
        if message.photo:
            await message.edit_caption(caption=text, reply_markup=reply_markup)
        else:
            await message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest as exc:
        if "message is not modified" not in exc.message.lower():
            raise


def _faq_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Как оставить заявку?", callback_data="faq:order")],
        [InlineKeyboardButton(text="Как формируется цена?", callback_data="faq:price")],
        [InlineKeyboardButton(text="Сроки и оплата", callback_data="faq:terms")],
        [InlineKeyboardButton(text="← В меню", callback_data="menu:main")],
    ])


def _lead_keyboard(lead_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Принять заявку", callback_data=f"lead:accept:{lead_id}"),
        InlineKeyboardButton(text="Отклонить", callback_data=f"lead:reject:{lead_id}"),
    ]])


def _format_lead(lead) -> str:
    return (
        f"Заявка #{lead['id']}\nИмя: {lead['name']}\nУслуга: {lead['service'] or 'не указана'}\n"
        f"Бюджет: {lead['budget'] or 'не указан'}\n\n{lead['task']}"
    )


async def _notify_owner(bot, settings: Settings, lead_id: int) -> None:
    if not settings.owner_id:
        log.warning("Owner notification skipped: OWNER_ID is not configured")
        return
    with _db(settings) as connection:
        lead = connection.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
        if not lead:
            return
        content = _format_lead(lead)
    try:
        await bot.send_message(settings.owner_id, content[:3900], reply_markup=_lead_keyboard(lead_id))
    except Exception:
        log.warning("Owner notification failed for lead id=%s", lead_id)


async def _start_order(message: Message, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(OrderForm.name)
    await message.answer(
        "Начнём с короткой заявки. Как к вам обращаться?\n\n"
        "Опишите идею своими словами — готовое техническое задание не нужно."
    )


@router.message(Command("start"))
@router.message(Command("menu"))
async def start(message: Message, state: FSMContext, settings: Settings) -> None:
    await state.clear()
    user = message.from_user
    subscribed = False
    if user:
        with _db(settings) as connection:
            connection.execute(
                "INSERT INTO users(user_id, name, username, joined) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET name = excluded.name, username = excluded.username",
                (user.id, user.full_name[:120], user.username or "", now_iso()),
            )
            row = connection.execute(
                "SELECT marketing_opt_in FROM users WHERE user_id=?", (user.id,)
            ).fetchone()
            subscribed = bool(row and row["marketing_opt_in"])
    keyboard = _main_menu_keyboard(settings, _owner(message, settings), subscribed)
    try:
        await message.answer_photo(FSInputFile(WELCOME_BANNER), caption=WELCOME_TEXT, reply_markup=keyboard)
    except (OSError, TelegramBadRequest):
        log.warning("Welcome banner unavailable; using text menu")
        await message.answer(WELCOME_TEXT, reply_markup=keyboard)



@router.callback_query(F.data == "menu:order")
async def menu_order(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    if callback.message:
        await _start_order(callback.message, state)


@router.callback_query(F.data == "menu:faq")
async def menu_faq(callback: CallbackQuery) -> None:
    if callback.message:
        await _edit_menu(callback.message, "Частые вопросы GALDREN UNIVERSE. Выберите тему:", reply_markup=_faq_keyboard())
    await callback.answer()


@router.callback_query(F.data.startswith("faq:"))
async def faq_answer(callback: CallbackQuery) -> None:
    answers = {
        "faq:order": "Нажмите «Оставить заявку» в меню и опишите задачу. Готовое техническое задание не требуется.",
        "faq:price": "Стоимость зависит от объёма задачи. После знакомства с описанием GALDREN UNIVERSE согласует оценку до начала работы.",
        "faq:terms": "Сроки и порядок оплаты согласуются до начала проекта и зависят от его объёма.",
    }
    answer = answers.get(callback.data or "")
    if callback.message and answer:
        back = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Частые вопросы", callback_data="menu:faq")],
            [InlineKeyboardButton(text="← В меню", callback_data="menu:main")],
        ])
        await _edit_menu(callback.message, answer, reply_markup=back)
    await callback.answer()


@router.callback_query(F.data == "menu:main")
async def menu_main(callback: CallbackQuery, settings: Settings) -> None:
    subscribed = False
    if callback.from_user:
        with _db(settings) as connection:
            row = connection.execute(
                "SELECT marketing_opt_in FROM users WHERE user_id=?", (callback.from_user.id,)
            ).fetchone()
            subscribed = bool(row and row["marketing_opt_in"])
    if callback.message:
        await _edit_menu(
            callback.message,
            WELCOME_TEXT,
            reply_markup=_main_menu_keyboard(settings, _owner(callback, settings), subscribed),
        )
    await callback.answer()


@router.callback_query(F.data == "menu:subscribe")
async def menu_subscribe(callback: CallbackQuery, settings: Settings) -> None:
    user = callback.from_user
    if user is None:
        await callback.answer("Не удалось определить аккаунт.", show_alert=True)
        return
    with _db(settings) as connection:
        _set_marketing_opt_in(connection, user, True)
    if callback.message:
        await _edit_menu(
            callback.message,
            "Готово. Вы будете получать сообщения GALDREN UNIVERSE о новых проектах и промокодах. "
            "Отписаться можно в любой момент кнопкой в меню или командой /unsubscribe.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="← В меню", callback_data="menu:main")
            ]]),
        )
    await callback.answer("Подписка включена.")


@router.callback_query(F.data == "menu:unsubscribe")
async def menu_unsubscribe(callback: CallbackQuery, settings: Settings) -> None:
    user = callback.from_user
    if user is None:
        await callback.answer("Не удалось определить аккаунт.", show_alert=True)
        return
    with _db(settings) as connection:
        _set_marketing_opt_in(connection, user, False)
    if callback.message:
        await _edit_menu(
            callback.message,
            "Вы отписаны от промокодов и новостей. Сервисные ответы по вашим заявкам останутся доступными.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="← В меню", callback_data="menu:main")
            ]]),
        )
    await callback.answer("Подписка отключена.")


@router.callback_query(F.data == "menu:myleads")
async def menu_my_leads(callback: CallbackQuery, settings: Settings) -> None:
    user = callback.from_user
    if user is None:
        await callback.answer("Не удалось определить аккаунт.", show_alert=True)
        return
    with _db(settings) as connection:
        rows = connection.execute(
            "SELECT id, service, status, created_at FROM leads WHERE user_id=? AND source IN ('telegram','bot') ORDER BY id DESC LIMIT 5",
            (user.id,),
        ).fetchall()
    if not callback.message:
        await callback.answer()
        return
    if not rows:
        text = "Пока нет заявок. Их можно создать через кнопку ниже."
    else:
        text = "Ваши последние заявки:\n" + "\n".join(
            f"#{row['id']} · {(row['service'] or 'услуга не указана')[:64]} · {(row['status'] or '')[:32]} · {(row['created_at'] or '')[:32]}"
            for row in rows
        )
    await _edit_menu(
        callback.message, text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Оставить заявку", callback_data="menu:order")],
            [InlineKeyboardButton(text="← В меню", callback_data="menu:main")],
        ]),
    )
    await callback.answer()


@router.callback_query(F.data == "menu:cabinet")
async def menu_cabinet(callback: CallbackQuery, settings: Settings) -> None:
    if not _owner(callback, settings):
        await callback.answer("Только для владельца.", show_alert=True)
        return
    if callback.message:
        await callback.message.answer(_owner_help())
    await callback.answer()


@router.message(Command("order"))
async def order_command(message: Message, state: FSMContext) -> None:
    await _start_order(message, state)


@router.message(Command("help"))
async def help_command(message: Message, state: FSMContext, settings: Settings) -> None:
    await state.clear()
    if _owner(message, settings):
        await message.answer(_owner_help())
        return
    await message.answer(
        "Помощь GALDREN UNIVERSE\n\n"
        "/start — меню студии\n/order — оставить заявку\n"
        "/myorders — проверить статус заявки\n/cancel — отменить заполнение формы\n"
        "/support — связаться со студией через сайт\n"
        "/subscribe и /unsubscribe — управлять новостной подпиской"
    )


@router.message(Command("subscribe"))
async def subscribe_command(message: Message, settings: Settings) -> None:
    if not message.from_user:
        return
    with _db(settings) as connection:
        _set_marketing_opt_in(connection, message.from_user, True)
    await message.answer(
        "Подписка включена. Вы будете получать промокоды и новости GALDREN UNIVERSE. "
        "Отписаться можно командой /unsubscribe."
    )


@router.message(Command("unsubscribe"))
async def unsubscribe_command(message: Message, settings: Settings) -> None:
    if not message.from_user:
        return
    with _db(settings) as connection:
        _set_marketing_opt_in(connection, message.from_user, False)
    await message.answer("Подписка отключена. Сервисные ответы по заявкам остаются доступными.")


@router.message(Command("support"))
async def support_command(message: Message, settings: Settings) -> None:
    await message.answer(
        "Напишите студии через раздел поддержки на сайте GALDREN UNIVERSE:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Открыть поддержку", url=f"{settings.public_base_url}/support")
        ]]),
    )


@router.callback_query(F.data == "order:start")
async def order_button(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    if callback.message:
        await _start_order(callback.message, state)


@router.message(OrderForm.name)
async def order_name(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()
    if not 2 <= len(name) <= 120:
        await message.answer("Имя должно содержать от 2 до 120 символов. Попробуйте ещё раз.")
        return
    await state.update_data(name=name)
    await state.set_state(OrderForm.service)
    await message.answer("Выберите направление:", reply_markup=_service_keyboard())


@router.callback_query(F.data.startswith("order:service:"), OrderForm.service)
async def order_service(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return
    service = callback.data.removeprefix("order:service:")
    if service not in {"Веб-дизайн", "Разработка сайта", "Графика и айдентика", "Другое"}:
        await callback.answer("Выберите направление из списка.", show_alert=True)
        return
    await state.update_data(service=service)
    await state.set_state(OrderForm.task)
    await callback.answer()
    await callback.message.answer("Что именно нужно сделать? Расскажите о цели и ожидаемом результате.")


@router.message(OrderForm.task)
async def order_task(message: Message, state: FSMContext) -> None:
    task = (message.text or "").strip()
    if not 10 <= len(task) <= 4000:
        await message.answer("Опишите задачу минимум в 10 символах и не длиннее 4000. Можно отправить /cancel.")
        return
    await state.update_data(task=task)
    await state.set_state(OrderForm.budget)
    await message.answer("Есть ориентир по бюджету? Если пока нет, напишите «не знаю».")


@router.message(OrderForm.budget)
async def order_budget(message: Message, state: FSMContext) -> None:
    budget = (message.text or "").strip()
    if len(budget) > 120:
        await message.answer("Укажите короткий ориентир до 120 символов.")
        return
    await state.update_data(budget=budget)
    await state.set_state(OrderForm.promo)
    await message.answer("Если у вас есть промокод, отправьте его. Если нет — напишите /skip.")


async def _save_telegram_lead(message: Message, state: FSMContext, bot, settings: Settings, promo: str = "", discount: int = 0) -> None:
    data = await state.get_data()
    user = message.from_user
    if user is None:
        await state.clear()
        await message.answer("Не удалось определить аккаунт. Начните заново командой /order.")
        return
    try:
        with _db(settings) as connection:
            lead_id = create_lead(
                connection, user_id=user.id, username=user.username or "", name=data["name"],
                task=data["task"], budget=data.get("budget", ""), service=data.get("service", ""),
                source="telegram", promo=promo, discount=discount,
            )
    except (ValueError, KeyError) as exc:
        await state.clear()
        await message.answer(f"Не получилось сохранить заявку: {exc}. Начните заново командой /order.")
        return
    await state.clear()
    await message.answer(
        f"Заявка #{lead_id} сохранена. GALDREN UNIVERSE посмотрит её и ответит вам здесь.\n"
        "Команда /myorders покажет статус."
    )
    await _notify_owner(bot, settings, lead_id)


@router.message(OrderForm.promo, Command("skip"))
async def order_skip_promo(message: Message, state: FSMContext, bot, settings: Settings) -> None:
    await _save_telegram_lead(message, state, bot, settings)


@router.message(OrderForm.promo)
async def order_promo(message: Message, state: FSMContext, bot, settings: Settings) -> None:
    code = (message.text or "").strip().upper()
    user_id = message.from_user.id if message.from_user else 0
    with _db(settings) as connection:
        valid, discount, reason = validate_promo(connection, code, user_id)
    if not valid:
        await message.answer(f"{reason} Проверьте код или отправьте /skip, чтобы продолжить без него.")
        return
    await _save_telegram_lead(message, state, bot, settings, promo=code, discount=discount)


@router.message(Command("cancel"), StateFilter("*"))
async def cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Действие отменено. Чтобы начать снова, используйте /order.")


@router.message(Command("myorders"))
async def my_orders(message: Message, settings: Settings) -> None:
    if not message.from_user:
        return
    with _db(settings) as connection:
        rows = connection.execute(
            "SELECT id, service, status, created_at FROM leads WHERE user_id = ? AND source IN ('telegram','bot') ORDER BY id DESC LIMIT 10",
            (message.from_user.id,),
        ).fetchall()
    if not rows:
        await message.answer("Заявок пока нет. Команда /order откроет короткую форму.")
        return
    text = "Ваши последние заявки:\n" + "\n".join(
        f"#{row['id']} · {row['service'] or 'проект'} · {row['status']} · {row['created_at'] or ''}" for row in rows
    )
    await message.answer(text[:3900])


@router.callback_query(F.data.startswith("lead:"))
async def handle_lead_decision(callback: CallbackQuery, settings: Settings) -> None:
    if not _owner(callback, settings):
        await callback.answer("Действие доступно только владельцу GALDREN UNIVERSE.", show_alert=True)
        return
    try:
        _, action, raw_id = callback.data.split(":", 2)
        lead_id = int(raw_id)
    except (ValueError, AttributeError):
        await callback.answer("Не удалось разобрать действие.", show_alert=True)
        return
    try:
        with _db(settings) as connection:
            if action == "accept":
                order_id = create_order_from_lead(connection, lead_id)
            elif action == "reject":
                update_lead_status(connection, lead_id, "rejected")
                order_id = None
            else:
                raise ValueError("unsupported action")
    except (LookupError, ValueError) as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await callback.answer("Заказ создан." if order_id else "Заявка отклонена.")
    if callback.message:
        await callback.message.edit_reply_markup(reply_markup=None)
        if order_id:
            await callback.message.answer(f"Заявка #{lead_id} принята как заказ #{order_id}.")


def _owner_help() -> str:
    return (
        "Панель GALDREN UNIVERSE\n\n"
        "/leads — новые заявки\n/orders — активные заказы\n/new — добавить заказ вручную\n"
        "/edit — изменить активный заказ\n/earn — доход и остаток оплат\n"
        "/stage ID ЭТАП — обновить этап\n/done ID — закрыть заказ\n"
        "/archive ID — архивировать заявку\n/status ID СТАТУС — статус заявки\n"
        "/price ID СУММА — цена\n/paid ID СУММА — учесть полученную оплату\n/debts — неоплаченные остатки\n"
        "/promo КОД ПРОЦЕНТ ЛИМИТ [ГГГГ-ММ-ДД]\n"
        "/notify КОД [all|clients|cold] — предложить промокод подписчикам\n"
        "/message ID_ЗАКАЗА ТЕКСТ — сервисное сообщение клиенту\n"
        "/stats — сводка\n/today — сегодняшние заявки\n"
        "/backup — проверенная копия базы\n"
        "/admin — эта справка"
    )


@router.message(Command("admin"))
async def admin_command(message: Message, settings: Settings) -> None:
    if not settings.owner_id:
        await message.answer("OWNER_ID не настроен. Административный доступ закрыт до конфигурации владельца.")
        return
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    await message.answer(_owner_help())


@router.message(Command("cabinet"))
async def owner_cabinet(message: Message, settings: Settings) -> None:
    await admin_command(message, settings)


@router.message(Command("leads"))
async def owner_leads(message: Message, settings: Settings) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    with _db(settings) as connection:
        rows = connection.execute("SELECT * FROM leads WHERE status = 'new' ORDER BY id LIMIT 10").fetchall()
    if not rows:
        await message.answer("Новых заявок нет.")
        return
    for row in rows:
        await message.answer(_format_lead(row)[:3900], reply_markup=_lead_keyboard(row["id"]))


@router.message(Command("orders", "list"))
async def owner_orders(message: Message, settings: Settings) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    with _db(settings) as connection:
        rows = connection.execute(
            "SELECT id, client, task, price, status, stage FROM orders WHERE lower(coalesce(status,'')) NOT IN ('closed','done','archived') ORDER BY id DESC LIMIT 20"
        ).fetchall()
    if not rows:
        await message.answer("Активных заказов нет.")
        return
    await message.answer("Активные заказы:\n" + "\n".join(
        f"#{row['id']} · {row['client']} · {row['status']} / {row['stage'] or 'этап не указан'} · {row['price'] or 'цена не указана'}"
        for row in rows
    )[:3900])


def _command_args(message: Message) -> list[str]:
    return (message.text or "").split()[1:]


def _edit_fields_keyboard(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Цена", callback_data=f"editf:{order_id}:price"),
            InlineKeyboardButton(text="Срок", callback_data=f"editf:{order_id}:deadline"),
        ],
        [
            InlineKeyboardButton(text="Задача", callback_data=f"editf:{order_id}:task"),
            InlineKeyboardButton(text="Заказчик", callback_data=f"editf:{order_id}:client"),
        ],
        [InlineKeyboardButton(text="Оплата", callback_data=f"editf:{order_id}:paid")],
    ])


@router.message(Command("new"))
async def owner_new_order(message: Message, state: FSMContext, settings: Settings) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    await state.clear()
    await state.set_state(ManualOrderForm.input)
    await message.answer(
        "Добавим заказ вручную. Отправьте одной строкой:\n\n"
        "Имя; Задача; Цена; Срок\n\n"
        "Пример: Ваня; Лендинг; 5000; 5\n"
        "Срок можно указать числом дней, «завтра», ДД.ММ, ГГГГ-ММ-ДД или «нет».\n"
        "Для отмены используйте /cancel."
    )


@router.message(ManualOrderForm.input)
async def save_manual_order(message: Message, state: FSMContext, settings: Settings) -> None:
    if not _owner(message, settings):
        await state.clear()
        return
    try:
        client, task, price, deadline = _parse_manual_order(message.text or "")
    except ValueError as exc:
        await message.answer(f"{exc}\nПопробуйте ещё раз или отмените через /cancel.")
        return
    with _db(settings) as connection:
        cursor = connection.execute(
            "INSERT INTO orders(client, task, price, deadline, status, paid, created_at, stage) "
            "VALUES (?, ?, ?, ?, 'active', 0, ?, 'accepted')",
            (client, task, price, deadline.isoformat() if deadline else "", now_iso()),
        )
        order_id = int(cursor.lastrowid)
        connection.execute(
            "INSERT INTO activity_log(user_id, kind, detail, created_at) VALUES (0, 'order_created', ?, ?)",
            (f"order:{order_id}:manual", now_iso()),
        )
    await state.clear()
    due = f"Срок: {deadline.strftime('%d.%m.%Y')}." if deadline else "Без срока."
    await message.answer(f"Заказ #{order_id} добавлен для {client}. {due}")


@router.message(Command("edit"))
async def owner_edit_order(message: Message, state: FSMContext, settings: Settings) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    await state.clear()
    with _db(settings) as connection:
        rows = connection.execute(
            "SELECT id, client, task FROM orders "
            "WHERE lower(coalesce(status, 'active')) NOT IN ('closed','done','archived','архив') "
            "ORDER BY id DESC LIMIT 10"
        ).fetchall()
    if not rows:
        await message.answer("Активных заказов нет — нечего менять.")
        return
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"№{row['id']} {row['client']}: {(row['task'] or '')[:24]}",
            callback_data=f"pickedit:{row['id']}",
        )]
        for row in rows
    ])
    await message.answer("Какой заказ изменить?", reply_markup=keyboard)


@router.callback_query(F.data.startswith("pickedit:"))
async def pick_order_to_edit(callback: CallbackQuery, state: FSMContext, settings: Settings) -> None:
    if not _owner(callback, settings):
        await callback.answer("Только для владельца.", show_alert=True)
        return
    try:
        order_id = int(callback.data.split(":", 1)[1])
    except (AttributeError, ValueError):
        await callback.answer("Некорректный номер заказа.", show_alert=True)
        return
    with _db(settings) as connection:
        order = connection.execute(
            "SELECT id FROM orders WHERE id=? AND lower(coalesce(status, 'active')) "
            "NOT IN ('closed','done','archived','архив')",
            (order_id,),
        ).fetchone()
    if not order:
        await callback.answer("Активный заказ не найден.", show_alert=True)
        return
    await state.clear()
    await state.update_data(edit_id=order_id)
    if callback.message:
        await callback.message.answer(f"Заказ №{order_id}. Что изменить?", reply_markup=_edit_fields_keyboard(order_id))
    await callback.answer()


@router.callback_query(F.data.startswith("editf:"))
async def choose_order_edit_field(callback: CallbackQuery, state: FSMContext, settings: Settings) -> None:
    if not _owner(callback, settings):
        await callback.answer("Только для владельца.", show_alert=True)
        return
    try:
        _, raw_id, field = callback.data.split(":", 2)
        order_id = int(raw_id)
    except (AttributeError, ValueError):
        await callback.answer("Некорректное поле заказа.", show_alert=True)
        return
    if field not in {"price", "paid", "deadline", "task", "client"}:
        await callback.answer("Неизвестное поле.", show_alert=True)
        return
    with _db(settings) as connection:
        exists = connection.execute("SELECT 1 FROM orders WHERE id=?", (order_id,)).fetchone()
    if not exists:
        await callback.answer("Заказ не найден.", show_alert=True)
        return
    prompts = {
        "price": "Новая цена (число):",
        "paid": "Сколько уже получено (сумма числом; 0 сбрасывает оплату):",
        "deadline": "Новый срок: число дней, «завтра», ДД.ММ, ГГГГ-ММ-ДД или «нет»:",
        "task": "Новая задача (до 4000 символов):",
        "client": "Имя заказчика (до 120 символов):",
    }
    await state.clear()
    await state.set_state(EditOrderForm.value)
    await state.update_data(edit_id=order_id, edit_field=field)
    if callback.message:
        await callback.message.answer(prompts[field] + " Для отмены используйте /cancel.")
    await callback.answer()


@router.message(EditOrderForm.value)
async def apply_order_edit(message: Message, state: FSMContext, settings: Settings) -> None:
    if not _owner(message, settings):
        await state.clear()
        return
    text = (message.text or "").strip()
    data = await state.get_data()
    order_id, field = data.get("edit_id"), data.get("edit_field")
    if not isinstance(order_id, int) or field not in {"price", "paid", "deadline", "task", "client"}:
        await state.clear()
        await message.answer("Сценарий изменения заказа устарел. Запустите /edit ещё раз.")
        return
    if text.casefold() == "отмена":
        await state.clear()
        await message.answer("Изменение отменено.")
        return
    try:
        if field in {"price", "paid"}:
            value = _parse_price(text)
            if field == "price":
                with _db(settings) as connection:
                    cursor = connection.execute("UPDATE orders SET price=? WHERE id=?", (value, order_id))
            else:
                with _db(settings) as connection:
                    cursor = connection.execute("UPDATE orders SET paid=? WHERE id=?", (value, order_id))
        elif field == "deadline":
            due = _parse_deadline(text)
            with _db(settings) as connection:
                cursor = connection.execute(
                    "UPDATE orders SET deadline=?, notified='' WHERE id=?",
                    (due.isoformat() if due else "", order_id),
                )
        else:
            limit = 120 if field == "client" else 4000
            if not text or len(text) > limit:
                raise ValueError(f"Текст должен содержать от 1 до {limit} символов.")
            column = "client" if field == "client" else "task"
            with _db(settings) as connection:
                cursor = connection.execute(f"UPDATE orders SET {column}=? WHERE id=?", (text, order_id))
    except ValueError as exc:
        await message.answer(f"{exc} Попробуйте ещё раз или отмените через /cancel.")
        return
    if cursor.rowcount == 0:
        await state.clear()
        await message.answer("Заказ не найден.")
        return
    await state.clear()
    await message.answer(f"Заказ №{order_id} обновлён.")


@router.message(Command("stage"))
async def owner_stage(message: Message, settings: Settings) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    args = _command_args(message)
    if len(args) < 2:
        await message.answer("Формат: /stage НОМЕР ЭТАП")
        return
    try:
        order_id, stage = int(args[0]), " ".join(args[1:])[:64]
    except ValueError:
        await message.answer("Укажите номер заказа числом.")
        return
    with _db(settings) as connection:
        cursor = connection.execute("UPDATE orders SET stage = ? WHERE id = ?", (stage, order_id))
    await message.answer("Этап заказа обновлён." if cursor.rowcount else "Заказ не найден.")


@router.message(Command("price"))
async def owner_price(message: Message, settings: Settings) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    args = _command_args(message)
    if len(args) < 2 or not args[0].isdigit():
        await message.answer("Формат: /price НОМЕР_ЗАКАЗА ЦЕНА")
        return
    value = " ".join(args[1:])[:120]
    with _db(settings) as connection:
        cursor = connection.execute("UPDATE orders SET price = ? WHERE id = ?", (value, int(args[0])))
    await message.answer("Стоимость обновлена." if cursor.rowcount else "Заказ не найден.")


@router.message(Command("deadline"))
async def owner_deadline(message: Message, settings: Settings) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    args = _command_args(message)
    if len(args) != 2 or not args[0].isdigit():
        await message.answer("Формат: /deadline НОМЕР_ЗАКАЗА ГГГГ-ММ-ДД")
        return
    try:
        deadline = date.fromisoformat(args[1]).isoformat()
    except ValueError:
        await message.answer("Дата должна быть в формате ГГГГ-ММ-ДД.")
        return
    with _db(settings) as connection:
        cursor = connection.execute("UPDATE orders SET deadline = ?, notified = 0 WHERE id = ?", (deadline, int(args[0])))
    await message.answer("Срок обновлён." if cursor.rowcount else "Заказ не найден.")


@router.message(Command("paid"))
async def owner_paid(message: Message, settings: Settings) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    args = _command_args(message)
    if len(args) != 2 or not args[0].isdigit():
        await message.answer("Формат: /paid НОМЕР_ЗАКАЗА СУММА")
        return
    try:
        paid = _parse_price(args[1])
    except ValueError as exc:
        await message.answer(str(exc))
        return
    with _db(settings) as connection:
        cursor = connection.execute("UPDATE orders SET paid = ? WHERE id = ?", (paid, int(args[0])))
    await message.answer("Сумма полученной оплаты обновлена." if cursor.rowcount else "Заказ не найден.")


@router.message(Command("debts"))
async def owner_debts(message: Message, settings: Settings) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    with _db(settings) as connection:
        rows = connection.execute(
            "SELECT id, client, price, paid, status, "
            "MAX(CAST(coalesce(price, '0') AS REAL) - CAST(coalesce(paid, 0) AS REAL), 0) AS remaining "
            "FROM orders WHERE CAST(coalesce(price, '0') AS REAL) > CAST(coalesce(paid, 0) AS REAL) "
            "AND lower(coalesce(status,'')) NOT IN ('closed','done','archived','архив') ORDER BY id DESC LIMIT 30"
        ).fetchall()
    if not rows:
        await message.answer("Неоплаченных остатков по активным заказам нет.")
    else:
        await message.answer("Остатки по активным заказам:\n" + "\n".join(
            f"#{row['id']} · {row['client']} · осталось {row['remaining']:,.2f} ₽" for row in rows
        )[:3900])


@router.message(Command("earn"))
async def owner_earnings(message: Message, settings: Settings) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    week_start = (date.today() - timedelta(days=7)).isoformat()
    month_start = (date.today() - timedelta(days=30)).isoformat()
    with _db(settings) as connection:
        active_total, active_count = connection.execute(
            "SELECT coalesce(sum(CAST(price AS REAL)), 0), count(*) FROM orders "
            "WHERE lower(coalesce(status,'')) NOT IN ('closed','done','archived','архив')"
        ).fetchone()
        done_total, done_count = connection.execute(
            "SELECT coalesce(sum(CAST(price AS REAL)), 0), count(*) FROM orders "
            "WHERE lower(coalesce(status,'')) IN ('closed','done')"
        ).fetchone()
        week_total, week_count = connection.execute(
            "SELECT coalesce(sum(CAST(price AS REAL)), 0), count(*) FROM orders "
            "WHERE lower(coalesce(status,'')) IN ('closed','done') AND closed_at >= ?", (week_start,)
        ).fetchone()
        month_total, month_count = connection.execute(
            "SELECT coalesce(sum(CAST(price AS REAL)), 0), count(*) FROM orders "
            "WHERE lower(coalesce(status,'')) IN ('closed','done') AND closed_at >= ?", (month_start,)
        ).fetchone()
        remaining = connection.execute(
            "SELECT coalesce(sum(MAX(CAST(coalesce(price,'0') AS REAL)-CAST(coalesce(paid,0) AS REAL),0)),0) "
            "FROM orders WHERE lower(coalesce(status,'')) NOT IN ('closed','done','archived','архив')"
        ).fetchone()[0]
    def amount(value):
        return f"{float(value or 0):,.0f}".replace(",", " ") + " ₽"
    await message.answer(
        f"Финансы по заказам\nАктивные: {active_count} · {amount(active_total)}\n"
        f"Закрыто за 7 дней: {week_count} · {amount(week_total)}\n"
        f"Закрыто за 30 дней: {month_count} · {amount(month_total)}\n"
        f"Закрыто всего: {done_count} · {amount(done_total)}\n"
        f"Остаток к оплате: {amount(remaining)}"
    )


@router.message(Command("notify"))
async def owner_promo_broadcast_preview(message: Message, settings: Settings) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    args = _command_args(message)
    if len(args) not in {1, 2}:
        await message.answer("Формат: /notify КОД [all|clients|cold]")
        return
    code = args[0].strip().upper()
    audience = args[1].casefold() if len(args) == 2 else "all"
    if audience not in PROMO_AUDIENCES:
        await message.answer("Фильтр должен быть all, clients или cold.")
        return
    with _db(settings) as connection:
        promo = connection.execute(
            "SELECT percent, expires FROM promos WHERE upper(code)=?", (code,)
        ).fetchone()
        if not promo:
            await message.answer("Промокод не найден.")
            return
        expires = str(promo["expires"] or "")
        if expires:
            try:
                expires_on = date.fromisoformat(expires[:10])
            except ValueError:
                await message.answer("Срок действия промокода задан некорректно; рассылка отменена.")
                return
            if expires_on < date.today():
                await message.answer("Срок действия промокода истёк; сначала обновите промокод.")
                return
        recipient_count = _promo_recipient_count(connection, code, audience, settings.owner_id or 0)
        if not recipient_count:
            await message.answer("Нет подписчиков, подходящих под этот фильтр и ещё не получавших код.")
            return
        campaign_id = _create_promo_broadcast(connection, code, audience, settings.owner_id or 0)
    expiry_text = f"до {expires[:10]}" if expires else "без срока окончания"
    audience_names = {"all": "всем подписчикам", "clients": "подписчикам с заявкой", "cold": "подписчикам без заявок"}
    preview = (
        f"Промокод {code} — скидка {promo['percent']}%, {expiry_text}.\n\n"
        "Чтобы воспользоваться кодом, отправьте боту /order и укажите его на последнем шаге."
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Подтвердить рассылку", callback_data=f"notifygo:{campaign_id}")],
        [InlineKeyboardButton(text="Отмена", callback_data=f"notifyno:{campaign_id}")],
    ])
    await message.answer(
        f"Проверьте рассылку. Получателей: {recipient_count} ({audience_names[audience]}).\n"
        f"Отправится не более {MAX_PROMO_BROADCAST} сообщений за одно подтверждение.\n\n"
        f"{preview}\n\nПолучают сообщения только пользователи, которые явно подписались.\n"
        "Подтверждение можно отменить до запуска.",
        reply_markup=keyboard,
    )


@router.callback_query(F.data.startswith("notifyno:"))
async def cancel_promo_broadcast(callback: CallbackQuery, settings: Settings) -> None:
    if not _owner(callback, settings):
        await callback.answer("Только для владельца.", show_alert=True)
        return
    try:
        broadcast_id = int(callback.data.split(":", 1)[1])
    except (AttributeError, ValueError):
        await callback.answer("Некорректный запрос.", show_alert=True)
        return
    with _db(settings) as connection:
        cursor = connection.execute(
            "UPDATE promo_broadcasts SET status='cancelled', finished_at=? "
            "WHERE id=? AND requested_by=? AND status='pending'",
            (now_iso(), broadcast_id, settings.owner_id),
        )
    if callback.message:
        await callback.message.edit_text("Рассылка отменена." if cursor.rowcount else "Рассылка уже запущена или закрыта.")
    await callback.answer()


@router.callback_query(F.data.startswith("notifygo:"))
async def confirm_promo_broadcast(callback: CallbackQuery, settings: Settings, bot) -> None:
    if not _owner(callback, settings):
        await callback.answer("Только для владельца.", show_alert=True)
        return
    try:
        broadcast_id = int(callback.data.split(":", 1)[1])
    except (AttributeError, ValueError):
        await callback.answer("Некорректный запрос.", show_alert=True)
        return
    owner_id = settings.owner_id or 0
    with _db(settings) as connection:
        preview = connection.execute(
            "SELECT b.code, b.audience, p.percent, p.expires FROM promo_broadcasts b "
            "JOIN promos p ON upper(p.code)=upper(b.code) "
            "WHERE b.id=? AND b.requested_by=? AND b.status='pending'",
            (broadcast_id, owner_id),
        ).fetchone()
        if not preview:
            await callback.answer("Эта рассылка уже обработана или промокод недоступен.", show_alert=True)
            return
        expires = str(preview["expires"] or "")
        if expires:
            try:
                if date.fromisoformat(expires[:10]) < date.today():
                    connection.execute(
                        "UPDATE promo_broadcasts SET status='cancelled', finished_at=? WHERE id=? AND status='pending'",
                        (now_iso(), broadcast_id),
                    )
                    await callback.answer("Срок действия промокода истёк.", show_alert=True)
                    return
            except ValueError:
                connection.execute(
                    "UPDATE promo_broadcasts SET status='cancelled', finished_at=? WHERE id=? AND status='pending'",
                    (now_iso(), broadcast_id),
                )
                await callback.answer("Срок промокода задан некорректно.", show_alert=True)
                return
        campaign, recipients = _claim_promo_broadcast(connection, broadcast_id, owner_id)
    if campaign is None:
        await callback.answer("Рассылка уже запущена или закрыта.", show_alert=True)
        return
    if callback.message:
        await callback.message.edit_text(f"Рассылка промокода {campaign['code']} началась.")
    await callback.answer("Рассылка запущена.")
    sent = failed = skipped = 0
    expiry_text = f"до {expires[:10]}" if expires else "без срока окончания"
    for recipient in recipients:
        user_id = int(recipient["user_id"])
        with _db(settings) as connection:
            consent = connection.execute(
                "SELECT marketing_opt_in FROM users WHERE user_id=?", (user_id,)
            ).fetchone()
        if not consent or not consent["marketing_opt_in"]:
            with _db(settings) as connection:
                connection.execute(
                    "UPDATE promo_users SET status='cancelled' WHERE upper(code)=upper(?) AND user_id=? AND status='sending'",
                    (campaign["code"], user_id),
                )
            skipped += 1
            continue
        name = " ".join((recipient["name"] or "").split())[:80] or "друг"
        text = (
            f"Привет, {name}! Промокод GALDREN UNIVERSE: {campaign['code']} — скидка {preview['percent']}%, "
            f"действует {expiry_text}.\n\nЧтобы воспользоваться, отправьте /order и укажите код на последнем шаге. "
            "Отписаться от новостей можно командой /unsubscribe."
        )
        try:
            await bot.send_message(user_id, text)
        except Exception:
            log.warning("Promo message failed for Telegram user id=%s", user_id)
            with _db(settings) as connection:
                connection.execute(
                    "UPDATE promo_users SET status='failed' WHERE upper(code)=upper(?) AND user_id=? AND status='sending'",
                    (campaign["code"], user_id),
                )
            failed += 1
        else:
            with _db(settings) as connection:
                connection.execute(
                    "UPDATE promo_users SET status='given', used_at=? WHERE upper(code)=upper(?) AND user_id=? AND status='sending'",
                    (now_iso(), campaign["code"], user_id),
                )
            sent += 1
        await asyncio.sleep(0.2)
    with _db(settings) as connection:
        connection.execute(
            "UPDATE promo_broadcasts SET status='completed', finished_at=?, sent=?, failed=?, skipped=? WHERE id=? AND status='sending'",
            (now_iso(), sent, failed, skipped, broadcast_id),
        )
    summary = f"Рассылка завершена. Отправлено: {sent}; не доставлено: {failed}; пропущено: {skipped}."
    if callback.message:
        await callback.message.answer(summary)


@router.message(Command("message"))
async def owner_message_client(message: Message, settings: Settings, bot) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    args = _command_args(message)
    if len(args) < 2 or not args[0].isdigit():
        await message.answer("Формат: /message НОМЕР_ЗАКАЗА ТЕКСТ")
        return
    with _db(settings) as connection:
        order = connection.execute("SELECT id, lead_user FROM orders WHERE id = ?", (int(args[0]),)).fetchone()
    if not order or not order["lead_user"]:
        await message.answer("Для заказа не связан Telegram-клиент.")
        return
    try:
        await bot.send_message(order["lead_user"], " ".join(args[1:])[:3900])
    except Exception:
        log.warning("Client service message failed for order id=%s", order["id"])
        await message.answer("Не удалось доставить сообщение клиенту.")
        return
    await message.answer("Сообщение отправлено клиенту.")


@router.message(Command("workchannel"))
async def owner_work_channel(message: Message, settings: Settings) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    args = _command_args(message)
    with _db(settings) as connection:
        if args:
            channel = args[0].strip()
            if len(channel) > 128:
                await message.answer("Слишком длинный идентификатор канала.")
                return
            _set_setting(connection, "work_channel", channel)
        else:
            channel = _setting(connection, "work_channel")
    await message.answer(f"Канал портфолио: {channel}" if channel else "Канал портфолио не задан. Используйте /workchannel @username или ID.")


@router.message(Command("revchannel"))
async def owner_review_channel(message: Message, settings: Settings) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    args = _command_args(message)
    with _db(settings) as connection:
        if args:
            channel = args[0].strip()
            if len(channel) > 128:
                await message.answer("Слишком длинный идентификатор канала.")
                return
            _set_setting(connection, "review_channel", channel)
        else:
            channel = _setting(connection, "review_channel")
    await message.answer(f"Канал отзывов: {channel}" if channel else "Канал отзывов не задан. Используйте /revchannel @username или ID.")


@router.message(Command("work"))
async def owner_add_work(message: Message, state: FSMContext, settings: Settings) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    await state.clear()
    await state.set_state(WorkForm.photo)
    await message.answer("Отправьте изображение работы одним сообщением. Можно отменить через /cancel.")


@router.message(WorkForm.photo, F.photo)
async def work_receive_photo(message: Message, state: FSMContext) -> None:
    await state.update_data(file_id=message.photo[-1].file_id)
    await state.set_state(WorkForm.caption)
    await message.answer("Напишите короткое название или подпись.")


@router.message(WorkForm.photo)
async def work_need_photo(message: Message) -> None:
    await message.answer("Нужно отправить изображение. Чтобы выйти, используйте /cancel.")


@router.message(WorkForm.caption)
async def work_receive_caption(message: Message, state: FSMContext) -> None:
    caption = (message.text or "").strip()
    if not caption or len(caption) > 600:
        await message.answer("Подпись должна быть до 600 символов.")
        return
    await state.update_data(caption=caption)
    await state.set_state(WorkForm.category)
    await message.answer("Укажите категорию работы (до 80 символов).")


@router.message(WorkForm.category)
async def work_receive_category(message: Message, state: FSMContext, settings: Settings) -> None:
    category = (message.text or "").strip()
    if not category or len(category) > 80:
        await message.answer("Категория должна быть до 80 символов.")
        return
    data = await state.get_data()
    with _db(settings) as connection:
        cursor = connection.execute(
            "INSERT INTO works(file_id, caption, category, status, created) VALUES (?, ?, ?, 'draft', ?)",
            (data["file_id"], data["caption"], category, now_iso()),
        )
    await state.clear()
    await message.answer(f"Работа #{cursor.lastrowid} сохранена как черновик. Опубликовать: /publishwork {cursor.lastrowid}.")


@router.message(Command("publishwork"))
async def owner_publish_work(message: Message, settings: Settings, bot) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    args = _command_args(message)
    if len(args) != 1 or not args[0].isdigit():
        await message.answer("Формат: /publishwork НОМЕР_РАБОТЫ")
        return
    with _db(settings) as connection:
        work = connection.execute("SELECT * FROM works WHERE id = ?", (int(args[0]),)).fetchone()
        channel = _setting(connection, "work_channel")
    if not work or not work["file_id"]:
        await message.answer("Работа или изображение не найдены.")
        return
    if not channel:
        await message.answer("Сначала укажите канал командой /workchannel.")
        return
    if work["channel_msg"] or work["status"] == "publishing":
        await message.answer("Эта работа уже публиковалась в канале.")
        return
    previous_status = work["status"]
    with _db(settings) as connection:
        cursor = connection.execute(
            "UPDATE works SET status='publishing' WHERE id=? AND status IN ('draft','published') "
            "AND channel_msg IS NULL",
            (work["id"],),
        )
    if cursor.rowcount == 0:
        await message.answer("Статус работы уже изменился. Обновите список и проверьте её.")
        return
    try:
        published = await bot.send_photo(
            channel, work["file_id"],
            caption=f"{work['caption'] or 'Работа GALDREN UNIVERSE'}\n{work['category'] or ''}"[:1024],
        )
    except Exception:
        with _db(settings) as connection:
            connection.execute("UPDATE works SET status=? WHERE id=? AND status='publishing'", (previous_status, work["id"]))
        log.warning("Portfolio publication failed for work id=%s", work["id"])
        await message.answer("Не удалось опубликовать работу. Проверьте права бота в канале.")
        return
    channel_ref = f"{published.chat.id}:{published.message_id}"
    with _db(settings) as connection:
        connection.execute("UPDATE works SET status='published', channel_msg=? WHERE id=? AND status='publishing'", (channel_ref, work["id"]))
    await message.answer(f"Работа #{work['id']} опубликована.")


@router.message(Command("publishreview"))
async def owner_publish_review(message: Message, settings: Settings, bot) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    args = _command_args(message)
    if len(args) != 1 or not args[0].isdigit():
        await message.answer("Формат: /publishreview НОМЕР_ОТЗЫВА")
        return
    with _db(settings) as connection:
        review = connection.execute("SELECT * FROM reviews WHERE id = ?", (int(args[0]),)).fetchone()
        channel = _setting(connection, "review_channel")
    if not review or review["status"] != "published" or not review["pub_format"]:
        await message.answer("Сначала проверьте и опубликуйте отзыв в админке сайта.")
        return
    if not channel:
        await message.answer("Сначала укажите канал командой /revchannel.")
        return
    if review["rev_msg"]:
        await message.answer("Этот отзыв уже публиковался в канале.")
        return
    with _db(settings) as connection:
        cursor = connection.execute(
            "UPDATE reviews SET rev_msg='publishing' WHERE id=? AND status='published' "
            "AND pub_format IS NOT NULL AND rev_msg IS NULL",
            (review["id"],),
        )
    if cursor.rowcount == 0:
        await message.answer("Статус отзыва уже изменился. Проверьте его и повторите.")
        return
    text = f"Отзыв GALDREN UNIVERSE · {review['stars']}/5\n\n{review['rtext']}\n— {review['name'] or 'Клиент'}"
    try:
        published = await bot.send_message(channel, text[:3900])
    except Exception:
        with _db(settings) as connection:
            connection.execute("UPDATE reviews SET rev_msg=NULL WHERE id=? AND rev_msg='publishing'", (review["id"],))
        log.warning("Review publication failed for review id=%s", review["id"])
        await message.answer("Не удалось опубликовать отзыв. Проверьте права бота в канале.")
        return
    ref = f"{published.chat.id}:{published.message_id}"
    with _db(settings) as connection:
        connection.execute("UPDATE reviews SET rev_msg=? WHERE id=? AND rev_msg='publishing'", (ref, review["id"]))
    await message.answer(f"Отзыв #{review['id']} опубликован.")


@router.message(Command("done"))
async def owner_done(message: Message, settings: Settings) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    args = _command_args(message)
    if len(args) != 1 or not args[0].isdigit():
        await message.answer("Формат: /done НОМЕР_ЗАКАЗА")
        return
    with _db(settings) as connection:
        cursor = connection.execute(
            "UPDATE orders SET status = 'closed', stage = 'done', closed_at = coalesce(closed_at, ?) WHERE id = ?",
            (now_iso(), int(args[0])),
        )
    await message.answer("Заказ закрыт. Попросите клиента оставить отзыв командой /reask." if cursor.rowcount else "Заказ не найден.")


@router.message(Command("archive"))
async def owner_archive(message: Message, settings: Settings) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    args = _command_args(message)
    if len(args) != 1 or not args[0].isdigit():
        await message.answer("Формат: /archive НОМЕР_ЗАЯВКИ")
        return
    try:
        with _db(settings) as connection:
            update_lead_status(connection, int(args[0]), "archived")
    except LookupError:
        await message.answer("Заявка не найдена.")
        return
    await message.answer("Заявка перенесена в архив. Данные сохранены.")


@router.message(Command("status"))
async def owner_status(message: Message, settings: Settings) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    args = _command_args(message)
    if len(args) != 2 or not args[0].isdigit():
        await message.answer("Формат: /status НОМЕР_ЗАЯВКИ СТАТУС")
        return
    try:
        with _db(settings) as connection:
            update_lead_status(connection, int(args[0]), args[1])
    except (LookupError, ValueError) as exc:
        await message.answer(str(exc))
        return
    await message.answer("Статус заявки обновлён.")


@router.message(Command("promo"))
async def owner_create_promo(message: Message, settings: Settings) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    args = _command_args(message)
    if len(args) not in {3, 4}:
        await message.answer("Формат: /promo КОД ПРОЦЕНТ ЛИМИТ [ГГГГ-ММ-ДД]")
        return
    code = args[0].strip().upper()
    try:
        percent, max_uses = int(args[1]), int(args[2])
        expires = datetime.fromisoformat(args[3]).date().isoformat() if len(args) == 4 else None
    except ValueError:
        await message.answer("Проверьте процент, лимит и дату.")
        return
    if not 3 <= len(code) <= 32 or not code.replace("_", "").isalnum() or not 1 <= percent <= 100 or max_uses < 0:
        await message.answer("Код должен быть из 3–32 букв/цифр, процент 1–100, лимит неотрицательный.")
        return
    try:
        with _db(settings) as connection:
            connection.execute(
                "INSERT INTO promos(code, percent, expires, max_uses, used_count, created, kind) VALUES (?, ?, ?, ?, 0, ?, 'percent')",
                (code, percent, expires, max_uses or None, now_iso()),
            )
    except Exception as exc:
        if "UNIQUE constraint failed" in str(exc):
            await message.answer("Такой промокод уже существует.")
            return
        raise
    await message.answer(f"Промокод {code} создан со скидкой {percent}%.")


@router.message(Command("stats"))
async def owner_stats(message: Message, settings: Settings) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    with _db(settings) as connection:
        leads = connection.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
        new_leads = connection.execute("SELECT COUNT(*) FROM leads WHERE status = 'new'").fetchone()[0]
        active = connection.execute("SELECT COUNT(*) FROM orders WHERE lower(coalesce(status,'')) NOT IN ('closed','done','archived')").fetchone()[0]
        reviews = connection.execute("SELECT COUNT(*) FROM reviews WHERE lower(coalesce(status,'')) IN ('published','public','approved')").fetchone()[0]
    await message.answer(f"Сводка GALDREN UNIVERSE\nВсего заявок: {leads}\nНовые: {new_leads}\nАктивные заказы: {active}\nОпубликованные отзывы: {reviews}")


@router.message(Command("today"))
async def owner_today(message: Message, settings: Settings) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    today = datetime.now(timezone.utc).date().isoformat()
    with _db(settings) as connection:
        rows = connection.execute(
            "SELECT id, name, status FROM leads WHERE substr(created_at,1,10) = ? ORDER BY id DESC LIMIT 30",
            (today,),
        ).fetchall()
    if not rows:
        await message.answer("Сегодня заявок пока нет.")
    else:
        await message.answer("Заявки за сегодня:\n" + "\n".join(f"#{row['id']} · {row['name']} · {row['status']}" for row in rows))


@router.message(Command("backup"))
async def owner_backup(message: Message, settings: Settings) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    destination = settings.backup_dir / f"orders-{stamp}.sqlite3"
    try:
        path = await asyncio.to_thread(backup_database, settings.database_path, destination)
    except Exception:
        log.exception("Verified database backup failed")
        await message.answer("Резервная копия не создана. Проверьте журнал сервиса; база не изменялась.")
        return
    await message.answer(f"Проверенная резервная копия создана: {path.name}")


@router.message(Command("reask"))
async def owner_reask(message: Message, settings: Settings, bot) -> None:
    if not _owner(message, settings):
        await message.answer("Команда доступна только владельцу GALDREN UNIVERSE.")
        return
    args = _command_args(message)
    if len(args) != 1 or not args[0].isdigit():
        await message.answer("Формат: /reask НОМЕР_ЗАКАЗА")
        return
    with _db(settings) as connection:
        order = connection.execute("SELECT id, lead_user, client FROM orders WHERE id = ?", (int(args[0]),)).fetchone()
    if not order or not order["lead_user"]:
        await message.answer("Для заказа не найден Telegram-клиент.")
        return
    try:
        await bot.send_message(order["lead_user"], f"Заказ #{order['id']} завершён. Если у вас есть минутка, оставьте отзыв командой /review.")
    except Exception:
        log.warning("Review reminder failed for order id=%s", order["id"])
        await message.answer("Не удалось отправить сообщение клиенту.")
        return
    await message.answer("Запрос отзыва отправлен клиенту.")


@router.message(Command("review"))
async def review_command(message: Message, state: FSMContext, settings: Settings) -> None:
    if not message.from_user:
        return
    with _db(settings) as connection:
        rows = connection.execute(
            "SELECT id, client FROM orders WHERE lead_user = ? AND lower(coalesce(status,'')) IN ('closed','done') ORDER BY id DESC LIMIT 10",
            (message.from_user.id,),
        ).fetchall()
    if not rows:
        await message.answer("Завершённых заказов для отзыва не найдено.")
        return
    with _db(settings) as connection:
        existing = {
            row[0] for row in connection.execute(
                "SELECT order_id FROM reviews WHERE user_id = ? AND order_id IS NOT NULL",
                (message.from_user.id,),
            ).fetchall()
        }
    rows = [row for row in rows if row["id"] not in existing]
    if not rows:
        await message.answer("Для всех завершённых заказов уже есть отзыв.")
        return
    await state.set_state(ReviewForm.order_id)
    await message.answer("Ответьте номером заказа, о котором хотите оставить отзыв:\n" + "\n".join(f"#{row['id']} · {row['client']}" for row in rows))


@router.message(ReviewForm.order_id)
async def review_order(message: Message, state: FSMContext, settings: Settings) -> None:
    try:
        order_id = int((message.text or "").replace("#", "").strip())
    except ValueError:
        await message.answer("Отправьте номер заказа числом.")
        return
    user_id = message.from_user.id if message.from_user else 0
    with _db(settings) as connection:
        order = connection.execute("SELECT id FROM orders WHERE id = ? AND lead_user = ? "
            "AND lower(status) IN ('closed', 'done') "
            "AND NOT EXISTS (SELECT 1 FROM reviews WHERE order_id = orders.id)", (order_id, user_id)).fetchone()
    if not order:
        await message.answer("Этот заказ не найден в вашем аккаунте.")
        return
    await state.update_data(order_id=order_id)
    await state.set_state(ReviewForm.stars)
    await message.answer("Оцените работу числом от 1 до 5.")


@router.message(ReviewForm.stars)
async def review_stars(message: Message, state: FSMContext) -> None:
    try:
        stars = int((message.text or "").strip())
    except ValueError:
        stars = 0
    if stars not in range(1, 6):
        await message.answer("Введите число от 1 до 5.")
        return
    await state.update_data(stars=stars)
    await state.set_state(ReviewForm.text)
    await message.answer("Напишите пару слов о работе (до 2000 символов).")


@router.message(ReviewForm.text)
async def review_text(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    if not text or len(text) > 2000:
        await message.answer("Отзыв должен содержать до 2000 символов.")
        return
    await state.update_data(text=text)
    await state.set_state(ReviewForm.consent)
    await message.answer("Разрешаете опубликовать текст отзыва на сайте после модерации? Ответьте «да» или «нет».")


def _save_telegram_review(connection, data, user, *, publish: bool, work_consent: bool = False) -> bool:
    if user is None:
        return False
    with transaction(connection):
        available = connection.execute(
            "SELECT 1 FROM orders WHERE id = ? AND lead_user = ? "
            "AND lower(status) IN ('closed', 'done') "
            "AND NOT EXISTS (SELECT 1 FROM reviews WHERE order_id = orders.id)",
            (data["order_id"], user.id),
        ).fetchone()
        if not available:
            return False
        connection.execute(
            "INSERT INTO reviews(order_id, user_id, name, stars, rtext, status, created, pub_format, work_consent) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (data["order_id"], user.id, user.full_name[:120], data["stars"], data["text"],
             "pending" if publish else "private", now_iso(), "text" if publish else None, int(work_consent)),
        )
    return True


@router.message(ReviewForm.consent)
async def review_consent(message: Message, state: FSMContext, settings: Settings, bot) -> None:
    answer = (message.text or "").strip().casefold()
    if answer not in {"да", "нет", "yes", "no"}:
        await message.answer("Пожалуйста, ответьте «да» или «нет».")
        return
    if answer not in {"да", "yes"}:
        data = await state.get_data()
        user = message.from_user
        with _db(settings) as connection:
            saved = _save_telegram_review(connection, data, user, publish=False)
        if not saved:
            await state.clear()
            await message.answer("Заказ недоступен или отзыв уже сохранён.")
            return
        await state.clear()
        await message.answer("Спасибо. Отзыв сохранён для владельца и не будет опубликован.")
        if settings.owner_id:
            try:
                await bot.send_message(settings.owner_id, "Получен закрытый отзыв. Он доступен только владельцу в панели модерации.")
            except Exception:
                log.warning("Private review notification failed")
        return
    await state.update_data(review_consent=True)
    await state.set_state(ReviewForm.work_consent)
    await message.answer("Разрешаете показать и эту работу в портфолио? Ответьте «да» или «нет».")


@router.message(ReviewForm.work_consent)
async def review_work_consent(message: Message, state: FSMContext, settings: Settings, bot) -> None:
    answer = (message.text or "").strip().casefold()
    if answer not in {"да", "нет", "yes", "no"}:
        await message.answer("Пожалуйста, ответьте «да» или «нет».")
        return
    data = await state.get_data()
    user = message.from_user
    with _db(settings) as connection:
        saved = _save_telegram_review(connection, data, user, publish=True, work_consent=answer in {"да", "yes"})
    if not saved:
        await state.clear()
        await message.answer("Заказ недоступен или отзыв уже сохранён.")
        return
    await state.clear()
    await message.answer("Спасибо! Отзыв отправлен владельцу на модерацию.")
    if settings.owner_id:
        try:
            await bot.send_message(settings.owner_id, "Получен отзыв на модерацию. Проверьте согласие автора и статус в админке GALDREN UNIVERSE.")
        except Exception:
            log.warning("Review moderation notification failed")


async def reminders_loop(bot, settings: Settings) -> None:
    """Send owner reminders for unanswered leads and approaching deadlines."""
    while True:
        if settings.owner_id:
            current = datetime.now(timezone.utc)
            with _db(settings) as connection:
                leads = connection.execute(
                    "SELECT id, name, created_at FROM leads WHERE status='new' AND coalesce(reminded,0)=0 ORDER BY id LIMIT 100"
                ).fetchall()
                orders = connection.execute(
                    "SELECT id, client, deadline FROM orders WHERE coalesce(notified,0)=0 "
                    "AND lower(coalesce(status,'')) NOT IN ('closed','done','archived') LIMIT 100"
                ).fetchall()
            for lead in leads:
                try:
                    created = datetime.fromisoformat(lead["created_at"] or "")
                    created = created.replace(tzinfo=created.tzinfo or timezone.utc)
                except ValueError:
                    continue
                if current - created < timedelta(hours=24):
                    continue
                try:
                    await bot.send_message(
                        settings.owner_id,
                        f"Напоминание: заявка #{lead['id']} от {lead['name'] or 'клиента'} ожидает ответа более суток.",
                        reply_markup=_lead_keyboard(lead["id"]),
                    )
                except Exception:
                    log.warning("Lead reminder failed for lead id=%s", lead["id"])
                    continue
                with _db(settings) as connection:
                    connection.execute("UPDATE leads SET reminded=1 WHERE id=? AND status='new'", (lead["id"],))
            for order in orders:
                try:
                    due = date.fromisoformat((order["deadline"] or "")[:10])
                except ValueError:
                    continue
                remaining = (due - current.date()).days
                if remaining < 0 or remaining > 1:
                    continue
                try:
                    await bot.send_message(
                        settings.owner_id,
                        f"Напоминание: срок заказа #{order['id']} ({order['client'] or 'клиент'}) "
                        f"{'сегодня' if remaining == 0 else 'завтра'}.",
                    )
                except Exception:
                    log.warning("Deadline reminder failed for order id=%s", order["id"])
                    continue
                with _db(settings) as connection:
                    connection.execute("UPDATE orders SET notified=1 WHERE id=?", (order["id"],))
        await asyncio.sleep(30 * 60)
