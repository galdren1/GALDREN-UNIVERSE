# GALDREN UNIVERSE

[![CI](https://github.com/galdren1/GALDREN-UNIVERSE/actions/workflows/ci.yml/badge.svg)](https://github.com/galdren1/GALDREN-UNIVERSE/actions/workflows/ci.yml)

**[Сайт студии](https://galdren.duckdns.org/) · [Каталог продуктов](https://galdren.duckdns.org/portfolio) · [Обновления](https://galdren.duckdns.org/updates)**

## Продукты студии

| Продукт | Где открыть |
| --- | --- |
| GALDREN UNIVERSE | [Сайт и портфолио](https://galdren.duckdns.org/) |
| GALDREN CINEMA | [Кейс кинотрекера](https://galdren.duckdns.org/portfolio/cinema) |
| Telegram-бот GALDREN | [@galdren0_bot](https://t.me/galdren0_bot) |
| Bluetooth Battery | [Релизы для Windows](https://github.com/galdren1/galdren-bluetooth-battery/releases) |
| Mini Player | [Релизы для Windows](https://github.com/galdren1/galdren-mini-player/releases) |

## Публичный исходный код

Этот репозиторий содержит открытый снимок платформы 2.0. Актуальный интерфейс и обновления студии доступны на рабочем сайте.

Сайт цифровой студии GALDREN. Сайт Flask и Telegram-бот
работают через общий слой бизнес-операций и одну SQLite-базу.

## Возможности

- Публичный сайт и профиль студии `/profile/GALDREN`.
- Адаптивное портфолио, карточки работ и опубликованные отзывы.
- Заявка с сайта или из Telegram; обе попадают в таблицу `leads`.
- Личный кабинет, статусы заявок, чат и обращения в поддержку.
- Заказы, промокоды и модерация отзывов/портфолио в админке.
- Публикация портфолио и согласованных отзывов в Telegram-каналы.
- Ручное создание/редактирование заказов, учёт частичных оплат и напоминания.
- Промокоды с подпиской на новости, предварительным просмотром и подтверждением.
- Отдельный безопасный сценарий создания первого администратора.
- Явная SQLite-миграция с резервной копией до изменения схемы.

## Локальный запуск

Требуется Python 3.11+.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Создайте `instance` и тестовую базу, затем запустите явную миграцию:

```powershell
New-Item -ItemType Directory -Force instance | Out-Null
python -m galdren.cli init-db --database instance/dev.db --backup-dir instance/backups
python site.py
```

Сайт будет доступен на `http://127.0.0.1:5000`. `site.py` не запускает
миграции автоматически и не выбирает production-базу без `DATABASE_PATH`.

Для запуска бота заполните локальные значения `TELEGRAM_BOT_TOKEN` и
`OWNER_ID` в `.env`, укажите тот же `DATABASE_PATH`, что у сайта, и выполните
`python bot.py`. Не запускайте бота на рабочей базе при локальной разработке.

Первого администратора сайта создают из доверенной консоли после инициализации
базы:

```powershell
python -m galdren.cli create-admin GALDREN --database instance/dev.db
```

Пароль вводится скрыто. Если аккаунт уже существует, его назначение первым
администратором требует явного `--authorize-existing` с точным логином.
Публичной команды самоназначения администратора нет.

## Переменные окружения

Скопируйте `.env.example` в `.env` для локального запуска. На Linux задайте те
же переменные через закрытый systemd EnvironmentFile или секрет-хранилище.
Сайт и бот должны использовать один `DATABASE_PATH`. Секреты и реальные
пользовательские данные не хранятся в Git.

## Проверки и резервные копии

```powershell
python -m unittest discover -v
python -m galdren.cli check-db --database instance/dev.db
python -m galdren.cli backup-db --database instance/dev.db --destination instance/backups/dev-copy.sqlite3
```

Резервирование использует SQLite Online Backup API и `integrity_check`.
Файлы БД, включая `-wal` и `-shm`, а также локальные загрузки и копии исключены
из Git.

## Структура

- `galdren/settings.py` — единая конфигурация и загрузка локального `.env`.
- `galdren/db.py`, `galdren/backup.py` — SQLite и безопасные операции с БД.
- `galdren/services.py`, `galdren/security.py` — общие правила и доступ.
- `galdren/web/` — фабрика Flask, страницы, маршруты и статические файлы.
- `galdren/telegram/` — фабрика aiogram и маршруты бота.
- `galdren/cli.py` — явные команды миграции, резервирования и первичной настройки.
- `site.py`, `bot.py` — тонкие точки входа для совместимости с текущими службами.
- `docs/` — архитектура, схема данных, безопасность и эксплуатация.

## Эксплуатация

- [Архитектура](ARCHITECTURE.md)
- [Безопасность](SECURITY.md)
- [Копии и восстановление](BACKUP_AND_RESTORE.md)
- [История релизов](CHANGELOG.md)

## Лицензия

Исходный код и техническая документация доступны по [лицензии MIT](LICENSE).
Название, логотип, баннер и фирменная графика описаны отдельно в [BRAND_ASSETS.md](BRAND_ASSETS.md).
