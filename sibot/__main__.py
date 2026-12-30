from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
from pathlib import Path
from urllib.request import getproxies

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.methods import SendMessage
from aiogram.types import LinkPreviewOptions

from .download import Downloader
from .drafts import Drafts
from .editor import Editor
from .handlers import COMMANDS, router
from .hub import Hub
from .library import Library
from .update import CHILD, RESTART, supervise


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


async def greet(hub: Hub, note: Path) -> None:
    """После перезапуска пишет тому, кто его попросил."""
    if note.exists():
        chat, text = json.loads(note.read_text("utf-8"))
        note.unlink()
        await hub.tg.soft(SendMessage(chat_id=chat, text=text, reply_markup=hub.access.menu(chat)))


async def main() -> int:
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
    code, note, stopping = 0, data / "restart.json", set()
    try:
        me = await bot.get_me()
        await downloader.start()
        hub = Hub(bot, me.username, Library(data, Path(os.getenv("PACKS_DIR", "packs"))), data,
                  int(os.getenv("OWNER_ID") or 0))
        await bot.set_my_commands(COMMANDS)
        await hub.announce_restored()
        dispatcher = Dispatcher(hub=hub, downloader=downloader, data=data,
                                editor=Editor(hub, Drafts(data), downloader, data))
        dispatcher.include_router(router)
        dispatcher.shutdown.register(hub.shutdown)

        def restart(chat: int, text: str) -> None:
            nonlocal code
            code = RESTART
            note.write_text(json.dumps([chat, text]), "utf-8")
            stopping.add(asyncio.create_task(dispatcher.stop_polling()))
        if os.getenv(CHILD):
            hub.restart = restart
        with contextlib.suppress(Exception):
            await greet(hub, note)
        await dispatcher.start_polling(bot)
    finally:
        await downloader.stop()
        await bot.session.close()
    return code


if __name__ == "__main__":
    sys.exit(asyncio.run(main()) if os.getenv(CHILD) else supervise())
