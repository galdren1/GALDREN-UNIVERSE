# Configuration

Both processes read the same settings through `config.py`.

## Local development

Copy `.env.example` to `.env`. The loader accepts simple `KEY=VALUE` lines,
optional `export KEY=VALUE`, comments, and matching single or double quotes.
It does not evaluate shell expressions. Values already present in the process
environment take precedence over `.env`.

## Ubuntu services

Set `TELEGRAM_BOT_TOKEN`, `OWNER_ID`, and `DATABASE_PATH` in a root-readable
systemd environment file. Point both services to the same absolute database
path. Keep the environment file outside the Git checkout and restrict its
permissions to the service account and administrator.

`OWNER_ID` is the authoritative configured owner when present. For migration
compatibility only, the bot can read an existing owner ID from the SQLite
`settings` table. `/admin` never assigns ownership to its caller.
