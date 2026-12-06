# Сейф Кирилла (@kirill_keys_bot)

Личный бот-хранилище токенов и важной информации.
Команды: `/save`, `/get`, `/list`, `/del`, `/help`.
Работает только с одного Telegram-аккаунта (владелец = первый, кто нажал Start).

Данные хранятся в Supabase Storage (приватный бакет `kirill-safe`, файл `vault.json`),
поэтому бот и ассистент видят одно и то же хранилище.

## Переменные окружения (Render → Environment)

| Переменная | Значение |
|---|---|
| `BOT_TOKEN` | токен из BotFather |
| `SUPABASE_URL` | `https://bmllmyxxkadaytbwpgko.supabase.co` |
| `SUPABASE_KEY` | service_role ключ Supabase |

## Запуск локально

```bash
BOT_TOKEN=... SUPABASE_URL=... SUPABASE_KEY=... python3 main.py
```

Самопроверка без Telegram: `TEST_MODE=1 ... python3 main.py`
