"""Обёртка над Bot API: лимиты, обрывы сети, переезд группы в супергруппу."""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

from aiogram import Bot
from aiogram.exceptions import (TelegramAPIError, TelegramMigrateToChat, TelegramNetworkError,
                                TelegramRetryAfter, TelegramServerError)
from aiogram.methods import TelegramMethod

log = logging.getLogger(__name__)


RETRY_MARGIN = 0.5  # секунд сверх того, что просит Телеграм


class Tg:
    def __init__(self, bot: Bot, on_migrate: Callable[[int, int], None]):
        self.bot, self.on_migrate = bot, on_migrate
        self.limits = 0  # сколько раз Телеграм просил подождать

    async def __call__(self, method: TelegramMethod) -> Any:
        failures = 0
        while True:
            try:
                return await self.bot(method)
            except TelegramRetryAfter as e:
                self.limits += 1
                log.info("лимит Телеграма, жду %s с", e.retry_after)
                await asyncio.sleep(e.retry_after + RETRY_MARGIN)
            except TelegramMigrateToChat as e:
                old = method.chat_id
                self.on_migrate(old, e.migrate_to_chat_id)
                method = method.model_copy(update={"chat_id": e.migrate_to_chat_id})
            except (TelegramNetworkError, TelegramServerError):
                failures += 1
                if failures > 4:
                    raise
                await asyncio.sleep(2 ** failures)

    async def soft(self, method: TelegramMethod) -> Any:
        """Необязательный запрос: при отказе Телеграма вернёт None."""
        try:
            return await self(method)
        except TelegramAPIError as e:
            log.debug("%s: %s", type(method).__name__, e)
            return None
