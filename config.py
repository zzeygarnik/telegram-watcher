import os
from typing import Optional, Union
from urllib.parse import urlparse

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def _parse_chat_id(raw: str) -> Union[int, str]:
    raw = raw.strip()
    if raw.lstrip("-").isdigit():
        return int(raw)
    return raw


def _parse_proxy(proxy_url: Optional[str]) -> Optional[dict]:
    if not proxy_url or not proxy_url.strip():
        return None
    parsed = urlparse(proxy_url.strip())
    if not parsed.scheme or not parsed.hostname or not parsed.port:
        raise ValueError(f"Invalid PROXY_URL format: {proxy_url!r}")
    proxy = {
        "scheme": parsed.scheme,
        "hostname": parsed.hostname,
        "port": parsed.port,
    }
    if parsed.username:
        proxy["username"] = parsed.username
    if parsed.password:
        proxy["password"] = parsed.password
    return proxy


def _parse_alert_chat(raw: Optional[str]) -> Optional[Union[int, str]]:
    if raw is None:
        return "me"
    val = raw.strip()
    if not val or val.lower() in {"none", "off", "false", "0"}:
        return None
    return _parse_chat_id(val)


# Telegram API credentials
API_ID: int = int(_require_env("API_ID"))
API_HASH: str = _require_env("API_HASH")
SESSION_NAME: str = os.environ.get("SESSION_NAME", "my_mirror_bot").strip()
SESSION_DIR: str = os.environ.get("SESSION_DIR", ".").strip()

# Optional proxy: socks5://user:pass@host:port or http://host:port
PROXY: Optional[dict] = _parse_proxy(os.environ.get("PROXY_URL"))

# Channels
SOURCE_CHANNEL: Union[int, str] = _parse_chat_id(_require_env("SOURCE_CHANNEL"))
TARGET_CHANNEL: Union[int, str] = _parse_chat_id(_require_env("TARGET_CHANNEL"))

# Mirroring & polling settings
HISTORY_DEPTH: int = int(os.environ.get("HISTORY_DEPTH", "300"))
SEND_DELAY: float = float(os.environ.get("SEND_DELAY", "1.5"))
API_TIMEOUT: float = float(os.environ.get("API_TIMEOUT", "30"))
ALBUM_MAX_WAIT: float = float(os.environ.get("ALBUM_MAX_WAIT", "12.0"))
ALBUM_POLL_INTERVAL: float = float(os.environ.get("ALBUM_POLL_INTERVAL", "0.6"))
FAST_POLL_INTERVAL: int = int(os.environ.get("FAST_POLL_INTERVAL", "10"))
CATCHUP_INTERVAL: int = int(os.environ.get("CATCHUP_INTERVAL", "300"))
KEEPALIVE_INTERVAL: int = int(os.environ.get("KEEPALIVE_INTERVAL", "300"))

# Alerts ("me" = Saved Messages; set to "off" to disable)
ALERT_CHAT_ID: Optional[Union[int, str]] = _parse_alert_chat(
    os.environ.get("ALERT_CHAT_ID", "me")
)
ALERT_COOLDOWN_SEC: int = int(os.environ.get("ALERT_COOLDOWN_SEC", "300"))

# PostgreSQL settings
DB_HOST: str = os.environ.get("DB_HOST", "localhost")
DB_PORT: int = int(os.environ.get("DB_PORT", "5432"))
DB_NAME: str = os.environ.get("DB_NAME", "telegram_watcher")
DB_USER: str = os.environ.get("DB_USER", "postgres")
DB_PASS: str = os.environ.get("DB_PASS", "")

LOG_LEVEL: str = os.environ.get("LOG_LEVEL", "INFO").upper()
