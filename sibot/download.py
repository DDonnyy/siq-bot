"""Скачивание файлов из Телеграма: до 20 МБ через Bot API, больше — через MTProto."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from aiogram import Bot
from aiogram.types import Message

from .pack import PackError

log = logging.getLogger(__name__)
BOT_API_LIMIT = 20 * 1024 * 1024


def telethon_proxy(url: str | None) -> dict | None:
    if not url:
        return None
    p = urlsplit(url)
    return {"proxy_type": p.scheme, "addr": p.hostname, "port": p.port, "rdns": True,
            "username": unquote(p.username) if p.username else None,
            "password": unquote(p.password) if p.password else None}


def attachment(message: Message) -> tuple[Any, str | None]:
    """Файл из сообщения и его вид: image, audio, video или None, если это не медиа."""
    if message.photo:
        return message.photo[-1], "image"
    if message.audio or message.voice:
        return message.audio or message.voice, "audio"
    if video := message.video or message.video_note or message.animation:
        return video, "video"
    if message.sticker:
        still = not (message.sticker.is_animated or message.sticker.is_video)
        return message.sticker, "image" if still else "video" if message.sticker.is_video else None
    if doc := message.document:
        mime, name = doc.mime_type or "", (doc.file_name or "").lower()
        for kind, ends in (("image", (".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".bmp")),
                           ("audio", (".mp3", ".ogg", ".opus", ".wav", ".flac", ".m4a", ".aac")),
                           ("video", (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"))):
            if mime.startswith(kind + "/") and "svg" not in mime or name.endswith(ends):
                return doc, kind
        return doc, None
    return None, None


class Downloader:
    def __init__(self, bot: Bot, data: Path, api_id: int = 0, api_hash: str = "", max_mb: int = 500,
                 proxy: str | None = None):
        self.bot, self.data, self.max_mb = bot, data, max_mb
        self.api_id, self.api_hash = api_id, api_hash
        self.proxy = proxy
        self.client = None

    async def start(self) -> None:
        if not (self.api_id and self.api_hash):
            log.info("API_ID/API_HASH не заданы: паки больше 20 МБ — только через папку packs/")
            return
        from telethon import TelegramClient
        self.client = TelegramClient(str(self.data / "mtproto"), self.api_id, self.api_hash, receive_updates=False,
                                     proxy=telethon_proxy(self.proxy))
        await self.client.start(bot_token=self.bot.token)
        log.info("MTProto подключён: можно присылать большие паки")

    async def stop(self) -> None:
        if self.client:
            await self.client.disconnect()

    async def fetch(self, message: Message, target: Path) -> None:
        file = attachment(message)[0]
        size = file.file_size or 0
        if size > self.max_mb * 1024 * 1024:
            raise PackError(f"Файл больше {self.max_mb} МБ — это слишком.")
        if size <= BOT_API_LIMIT:
            await self.bot.download(file, target, timeout=300)
        elif self.client:
            source = await self.client.get_messages(message.chat.id, ids=message.message_id)
            if not source or not await self.client.download_media(source, file=str(target)):
                raise PackError("Не получилось скачать файл, попробуй прислать ещё раз.")
        else:
            raise PackError(
                f"Файл весит {size / 1024 / 1024:.0f} МБ, а обычному боту Телеграм отдаёт файлы только до 20 МБ. "
                "Владельцу бота нужно задать API_ID и API_HASH (см. README). Готовый .siq можно ещё положить в папку packs/.")
