from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

from dotenv import load_dotenv


def parse_timezone(value: str) -> tzinfo:
    """Parse an IANA timezone name or UTC offset like '+05:00' / '-03:00'."""
    cleaned = value.strip()
    if not cleaned or cleaned.upper() == "UTC":
        return timezone.utc
    if cleaned[0] in ("+", "-") and ":" in cleaned:
        sign = 1 if cleaned[0] == "+" else -1
        hours_str, mins_str = cleaned[1:].split(":", 1)
        return timezone(sign * timedelta(hours=int(hours_str), minutes=int(mins_str)))
    return ZoneInfo(cleaned)


def parse_ssl_verify(value: str) -> bool | str:
    """Parse MAX_SSL_VERIFY into bool or CA bundle path."""
    cleaned = value.strip()
    lowered = cleaned.lower()
    if lowered in ("", "true", "1", "yes"):
        return True
    if lowered in ("false", "0", "no"):
        return False
    return cleaned


def parse_reminder_minutes(value: str) -> list[int]:
    """Parse comma-separated reminder offsets in minutes, sorted descending."""
    offsets: list[int] = []
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        minutes = int(part)
        if minutes >= 0 and minutes not in offsets:
            offsets.append(minutes)
    return sorted(offsets, reverse=True) or [60, 15]


@dataclass(frozen=True)
class Config:
    bot_token: str
    api_base_url: str
    tz: tzinfo
    database_path: str
    reminder_poll_interval: int
    default_reminder_minutes: list[int]
    ssl_verify: bool | str
    web_host: str = "127.0.0.1"
    web_port: int = 8080
    author_password: str = "dsn83zs199"


def load_config(require_token: bool = True) -> Config:
    """Load configuration from environment variables and .env file."""
    load_dotenv()
    token = os.getenv("MAX_BOT_TOKEN", "").strip()
    if require_token and not token:
        raise ValueError("MAX_BOT_TOKEN is not set. Add it to .env or environment variables.")

    return Config(
        bot_token=token,
        api_base_url=os.getenv("MAX_API_BASE_URL", "https://platform-api2.max.ru").rstrip("/"),
        tz=parse_timezone(os.getenv("BOT_TIMEZONE", "+05:00")),
        database_path=os.getenv("DATABASE_PATH", "./data/max_bot.db"),
        reminder_poll_interval=max(5, int(os.getenv("REMINDER_POLL_INTERVAL", "20"))),
        default_reminder_minutes=parse_reminder_minutes(
            os.getenv("DEFAULT_REMINDER_MINUTES", "1440,60,15")
        ),
        ssl_verify=parse_ssl_verify(os.getenv("MAX_SSL_VERIFY", "true")),
        web_host=os.getenv("WEB_HOST", "127.0.0.1").strip() or "127.0.0.1",
        web_port=int(os.getenv("WEB_PORT", "8080")),
        author_password=os.getenv("AUTHOR_PASSWORD", "dsn83zs199").strip() or "dsn83zs199",
    )
