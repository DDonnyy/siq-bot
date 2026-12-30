from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path
from urllib.request import getproxies

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.types import LinkPreviewOptions

from .download import Downloader
from .drafts import Drafts
from .editor import Editor
from .handlers import COMMANDS, router
from .hub import Hub
from .library import Library


def load_env(path: Path) -> None:
    if path.exists():
        for line in path.read_text("utf-8-sig").splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and not key.startswith("#"):
                os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def find_proxy() -> str | None:
    """PROXY из .env, иначе системный прокси. PROXY=off — всегда напрямую."""
    proxy = os.getenv("PROXY", "").strip()
    if proxy.lower() == "off":
        return None
    if not proxy:
        system = getproxies()
        proxy = system.get("https") or system.get("all") or ""
    if proxy and "://" not in proxy:
        proxy = f"http://{proxy}"
    return proxy.replace("https://", "http://", 1) or None  # до самого прокси соединение без TLS


async def main() -> None:
    load_env(Path(".env"))
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    token = os.getenv("BOT_TOKEN")
    if not token:
        sys.exit("Нужен BOT_TOKEN: скопируй .env.example в .env и впиши токен от @BotFather.")
    data = Path(os.getenv("DATA_DIR", "data"))
    data.mkdir(parents=True, exist_ok=True)
    proxy = find_proxy()
    if proxy:
        logging.info("Телеграм через прокси %s", proxy.rpartition("@")[2].rpartition("/")[2] or "из настроек")
    bot = Bot(token, session=AiohttpSession(proxy=proxy), default=DefaultBotProperties(
        parse_mode="HTML", link_preview=LinkPreviewOptions(is_disabled=True)))
    downloader = Downloader(bot, data, int(os.getenv("API_ID") or 0), os.getenv("API_HASH", ""),
                            int(os.getenv("MAX_PACK_MB") or 500), proxy)
    try:
        me = await bot.get_me()
        await downloader.start()
        hub = Hub(bot, me.username, Library(data, Path(os.getenv("PACKS_DIR", "packs"))), data)
        await bot.set_my_commands(COMMANDS)
        await hub.announce_restored()
        dispatcher = Dispatcher(hub=hub, downloader=downloader, data=data,
                                editor=Editor(hub, Drafts(data), downloader, data))
        dispatcher.include_router(router)
        dispatcher.shutdown.register(hub.shutdown)
        await dispatcher.start_polling(bot)
    finally:
        await downloader.stop()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
