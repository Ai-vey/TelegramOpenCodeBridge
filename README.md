# Telegram → OpenCode bridge

Мост между Telegram и локальным кодинг-агентом OpenCode: сообщения из личного чата уходят в выбранную сессию OpenCode, агент работает, ответ возвращается в Telegram. **Только стандартная библиотека Python 3.9+**, ни одной сторонней зависимости.

## Как устроен цикл

```
getUpdates (long polling, timeout=25)
   │ белый список: allowed_users + chat.type == "private"
   ▼
POST /api/session/{id}/prompt        → since = time.created
   │
POST /api/experimental/session/{id}/wait   (блокирующее ожидание, 5–60 с шагами)
   │
GET  /api/session/{id}/message?limit=50    (фильтр assistant + time.created >= since)
   │
sendMessage (разбивка на чанки ≤4000 символов по последнему \n)
```

Ключевые решения:
- **Long polling с `offset`** — без вебхуков, публичного адреса и TLS-сертификата; сбои сети переживаются перезапуском цикла с паузой 5 с.
- **Блокирующее ожидание** `/api/experimental/.../wait` вместо активного polling'а статуса сессии; общий дедлайн `wait_timeout` (600 с) и `poll_interval` (2 с) между циклами.
- **Delta-сбор ответа по timestamp** `since` — в ответ попадают только сообщения, порождённые этим запросом, плюс отдельно извлекаются `error.message` провайдера.
- **Basic-авторизация** локального API: `opencode:<password>`, пароль читается из `~/.config/opencode/service.json` (или `OPENCODE_PASSWORD`).
- **Автообнаружение адреса сервиса** через встроенный `opencode-cli.exe api get /api/info` (порт меняется при перезапуске desktop-приложения), fallback `http://127.0.0.1:28894`.
- **`/new` наследует `model` и `agent`** у текущей сессии, чтобы новая сессия не свалилась на недоступную глобальную модель.
- **Поддержка прокси** (`proxy` в конфиге или `HTTPS_PROXY`), ручная сборка `multipart/form-data` для `sendPhoto`.

## Команды

`/start`, `/help`, `/session`, `/new`, `/status`, `/stop` (interrupt), `/id`. Весь остальной текст уходит агенту с префиксом `[Telegram · {user}]`.

## Установка

1. Создать бота у [@BotFather](https://t.me/BotFather), скопировать `config.example.json` в `config.json`, вставить токен и свои ID в `allowed_users`.
2. `python telegram_opencode_bot.py` (или `run_bot.bat`).

Приоритет конфигурации: переменные окружения `TELEGRAM_BOT_TOKEN`, `OPENCODE_BASE_URL`, `OPENCODE_SESSION_ID`, `OPENCODE_PASSWORD`, `TELEGRAM_ALLOWED_USERS` > `config.json`.

`config.json` и `bot.log` добавлены в `.gitignore` — они содержат токен и ID сессии.
