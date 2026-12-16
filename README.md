# 📡 Telegram-Watcher

A self-hosted Telegram channel mirroring bot that copies posts from a source channel to a mirror channel without exposing the original source. Built with Python 3.12, [Kurigram](https://github.com/KurimuzonAkuma/pyrogram) (maintained Pyrogram fork), PostgreSQL (`asyncpg`), and Docker Compose.

---

## ✨ Features

- **Silent mirroring** — original posts are copied (no "Forwarded from" header), preserving formatting, media spoilers, and captions
- **Smart forwarding** — if a post in the source channel is itself a forward from another user or channel, attribution is preserved (`forward_origin` / `forward_date`)
- **Reply chains** — tracks `source_msg_id → target_msg_id` in PostgreSQL so replies inside the source channel link to the corresponding mirrored post
- **Fast polling + live events** — combines live MTProto updates with a lightweight 10-second `fast_poll` check (single-message probe + delta fetch)
- **Startup & periodic catchup** — checks the last `HISTORY_DEPTH` messages on launch and runs a quiet 5-minute safety-net catchup
- **Smart album sync** — dynamically polls `get_media_group` until part count stabilizes, copies albums intact, and saves every slide's ID atomically
- **FloodWait & retry resilience** — automatic `FloodWait` sleep/retry, exponential backoff on timeouts/5xx errors, forward fallback for uncopyable posts, and permanent-error skipping to prevent infinite retry loops
- **Self-healing keepalive & watchdog** — monitors both the worker task and Telegram connectivity; triggers a clean restart on sustained disconnect so Docker recovers cleanly
- **Telegram alerts** — throttled error notifications sent to Saved Messages (`ALERT_CHAT_ID=me`)
- **Docker Compose ready** — slim Python 3.12 image with `kuricrypt` + `uvloop`, log rotation (`20m × 3`), and directory-mounted session storage

---

## 🗂️ Project Structure

```
telegram-watcher/
├── main.py              # Bot core: live handler, fast poll, catchup, worker, retries, alerts
├── storage.py           # Async PostgreSQL storage (asyncpg) & additive schema migrations
├── config.py            # Environment-driven configuration loader (no hardcoded secrets)
├── .env.example         # Environment configuration template (copy to .env)
├── create_session.py    # Utility: interactive Telegram login to create .session file
├── scan.py              # Utility: print real numeric chat IDs of incoming messages
├── reset_db.py          # Utility: remove specific message IDs from DB to re-mirror them
├── requirements.txt     # Python dependencies (kurigram[fast], asyncpg, python-dotenv)
├── Dockerfile           # Python 3.12-slim container image
├── docker-compose.yml   # Compose service with log rotation and session volume
└── .gitignore
```

> ⚠️ `.env` and `*.session` files are **never** committed to the repository.

---

## ⚙️ Configuration

Copy `.env.example` to `.env` and fill in your values:

```bash
cp .env.example .env
```

Key variables in `.env`:

```env
API_ID=1234567
API_HASH=your_api_hash_here
SESSION_NAME=my_mirror_bot
SESSION_DIR=/app/session

SOURCE_CHANNEL=-1001234567890
TARGET_CHANNEL=-1009876543210

# Optional proxy: socks5://user:pass@host:port or http://host:port
PROXY_URL=

HISTORY_DEPTH=300
SEND_DELAY=1.5
FAST_POLL_INTERVAL=10
CATCHUP_INTERVAL=300
KEEPALIVE_INTERVAL=300

# Alerts ("me" = Saved Messages, chat ID, or "off" to disable)
ALERT_CHAT_ID=me
ALERT_COOLDOWN_SEC=300

DB_HOST=localhost
DB_PORT=5432
DB_NAME=telegram_watcher
DB_USER=postgres
DB_PASS=your_password
```

---

## 🚀 Getting Started

### Prerequisites

- Docker & Docker Compose
- A Telegram user account (`API_ID` / `API_HASH` from [my.telegram.org](https://my.telegram.org))
- PostgreSQL database

### 1. Create the database

```sql
CREATE DATABASE telegram_watcher;
```

Tables `posted_messages` and `bot_logs` (including additive migrations) are created automatically on startup.

### 2. Configure `.env` & generate the Telegram session

```bash
cp .env.example .env
# Edit .env with your credentials and channel IDs

pip install -r requirements.txt
SESSION_DIR=./session python create_session.py
```

Follow the interactive login prompt (phone number + Telegram code). This creates `./session/my_mirror_bot.session`.

### 3. Run with Docker Compose

```bash
docker compose up -d --build
docker logs -f --tail 50 tg-mirror
```

---

## 🔄 Redeploying after updates

```bash
git pull
docker compose up -d --build
```

---

## 🛠️ Utility Scripts

- **`create_session.py`** — authenticates your Telegram user account and writes the `.session` file into `SESSION_DIR`.
- **`scan.py`** — prints the real numeric chat ID of any channel that receives a message.
- **`reset_db.py`** — deletes selected `msg_id` rows from `posted_messages` so the next catchup re-mirrors them.

---

## 📦 Tech Stack

| Component        | Technology |
|------------------|------------|
| Telegram client  | [Kurigram](https://github.com/KurimuzonAkuma/pyrogram) (`kuricrypt` + `uvloop`) |
| Database         | PostgreSQL via [asyncpg](https://github.com/MagicStack/asyncpg) |
| Runtime          | Python 3.12 |
| Containerization | Docker & Docker Compose |

---

## 🔒 Security Notes

- Never commit `.env` or `.session` files — both are covered by `.gitignore`
- Keep `.env` permissions restricted (`chmod 600 .env`)
- A `.session` file grants full access to the Telegram account

---

## 📄 License

MIT License. Use at your own risk.

---
---

# 📡 Telegram-Watcher (на русском)

Самохостируемый бот для зеркалирования Telegram-каналов. Копирует посты из канала-источника в канал-зеркало без указания источника, сохраняя альбомы, форматирование и цепочки ответов. Написан на Python 3.12, [Kurigram](https://github.com/KurimuzonAkuma/pyrogram), PostgreSQL (`asyncpg`) и Docker Compose.

---

## ✨ Возможности

- **Тихое зеркалирование** — оригинальные посты копируются без шапки «Переслано от», с сохранением форматирования и спойлеров
- **Умная пересылка** — если пост в источнике сам является репостом, оригинальное авторство сохраняется
- **Цепочки ответов (reply)** — в PostgreSQL хранится связка `source_msg_id → target_msg_id`, поэтому ответы внутри канала сохраняют связь в зеркале
- **Быстрый опрос + live-события** — совмещает live-апдейты MTProto и лёгкий `fast_poll` каждые 10 секунд
- **Catchup при запуске и страховка** — добирает пропущенные посты за `HISTORY_DEPTH` при старте и проверяет их раз в 5 минут в тихом режиме
- **Умная синхронизация альбомов** — ждёт стабилизации числа частей через `get_media_group` и атомарно сохраняет ID всех слайдов
- **Устойчивость к `FloodWait` и сбоям** — автоматическое ожидание `FloodWait`, экспоненциальные повторы при таймаутах/5xx, fallback на пересылку для некопируемых постов и пометка `SKIPPED` для удалённых/недоступных сообщений (без бесконечных циклов)
- **Keepalive и Watchdog** — следит за воркером и соединением с Telegram; при устойчивом обрыве корректно завершает процесс для чистого рестарта в Docker
- **Алерты в Telegram** — троттленные уведомления об ошибках в «Избранное» (`ALERT_CHAT_ID=me`)
- **Docker Compose** — лёгкий образ Python 3.12, ротация логов (`20m × 3`) и монтирование директории `./session`

---

## 🚀 Быстрый старт

1. Создай БД `telegram_watcher` в PostgreSQL (таблицы создадутся автоматически).
2. Скопируй `.env.example` в `.env` и заполни креды и ID каналов.
3. Создай сессию Telegram:
   ```bash
   pip install -r requirements.txt
   SESSION_DIR=./session python create_session.py
   ```
4. Запусти контейнер:
   ```bash
   docker compose up -d --build
   docker logs -f --tail 50 tg-mirror
   ```

---

## 🔒 Безопасность

- Никогда не коммить `.env` и `.session` файлы — они добавлены в `.gitignore`.
- На сервере ограничь права на `.env`: `chmod 600 .env`.
- Файл `.session` даёт полный доступ к аккаунту Telegram.
