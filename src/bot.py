from __future__ import annotations

import asyncio
import logging
import os
import signal

from src.config import load_config
from src.handlers import UpdateHandler
from src.max_client import MaxApiError, MaxClient
from src.scheduler import run_reminder_loop
from src.storage import Storage
from src.web_ui import start_web_server

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


async def run_polling(
    client: MaxClient,
    storage: Storage,
    handler: UpdateHandler,
    stop_event: asyncio.Event,
) -> None:
    """Long-poll MAX Bot API updates and dispatch them."""
    marker_raw = storage.get_meta("updates_marker")
    marker: int | None = int(marker_raw) if marker_raw is not None else None
    logger.info("Starting long polling (marker=%s)", marker)

    while not stop_event.is_set():
        try:
            data = await client.get_updates(marker=marker, timeout=30)
            updates = data.get("updates") or []
            for upd in updates:
                try:
                    await handler.handle_update(upd)
                except Exception:
                    logger.exception("Error handling update: %s", upd)

            next_marker = data.get("marker")
            if next_marker is not None:
                marker = int(next_marker)
                storage.set_meta("updates_marker", str(marker))
        except MaxApiError as exc:
            logger.warning("MAX API polling error: %s", exc)
            await asyncio.sleep(5)
        except Exception:
            logger.exception("Unexpected polling error")
            await asyncio.sleep(5)


async def main() -> None:
    config = load_config(require_token=True)
    storage = Storage(config.database_path)
    stop_event = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    async with MaxClient(
        token=config.bot_token,
        base_url=config.api_base_url,
        ssl_verify=config.ssl_verify,
    ) as client:
        me = await client.get_me()
        bot_username = me.get("username")
        logger.info("Connected to MAX Bot API as %s (id=%s, username=%s)", me.get("name"), me.get("user_id"), bot_username)

        try:
            await client.set_my_commands(
                [
                    {"name": "start", "description": "Главное меню и панель расписания"},
                    {"name": "add_lesson", "description": "Создать занятие"},
                    {"name": "lessons", "description": "Предстоящие занятия"},
                    {"name": "settings", "description": "Настройка напоминаний"},
                    {"name": "students", "description": "Список учеников"},
                ]
            )
            logger.info("Registered bot commands menu in MAX")
        except MaxApiError as exc:
            logger.warning("Could not register bot commands: %s", exc)

        handler = UpdateHandler(
            storage=storage,
            client=client,
            tz=config.tz,
            default_reminder_minutes=config.default_reminder_minutes,
            bot_username=bot_username,
            author_password=config.author_password,
        )

        web_server = None
        if os.getenv("ENABLE_WEB_UI", "false").lower() in ("true", "1", "yes"):
            web_server = start_web_server(
                storage=storage,
                client=client,
                loop=loop,
                tz=config.tz,
                fallback_reminders=config.default_reminder_minutes,
                host=config.web_host,
                port=config.web_port,
            )

        try:
            await asyncio.gather(
                run_polling(client, storage, handler, stop_event),
                run_reminder_loop(
                    storage=storage,
                    client=client,
                    tz=config.tz,
                    poll_interval=config.reminder_poll_interval,
                    stop_event=stop_event,
                ),
            )
        finally:
            if web_server is not None:
                web_server.shutdown()
                web_server.server_close()
            storage.close()


if __name__ == "__main__":
    asyncio.run(main())
