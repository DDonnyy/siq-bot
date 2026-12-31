"""Обёртка над Bot API: лимиты, обрывы сети, переезд группы в супергруппу."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict, deque
from typing import Any, Callable

from aiogram import Bot
from aiogram.exceptions import (TelegramAPIError, TelegramMigrateToChat, TelegramNetworkError,
                                TelegramRetryAfter, TelegramServerError)
from aiogram.methods import TelegramMethod

log = logging.getLogger(__name__)


RETRY_MARGIN = 0.5  # секунд сверх того, что просит Телеграм
MINUTE = 60.0
SPARE = 13  # в группе можно около 20 сообщений и правок в минуту; остальное бережём для вопросов и кнопок


class Tg:
    def __init__(self, bot: Bot, on_migrate: Callable[[int, int], None]):
        self.bot, self.on_migrate = bot, on_migrate
        self.limits = 0  # сколько раз Телеграм просил подождать
        self._sent: dict[int, deque[float]] = defaultdict(deque)  # группа → когда туда писали

    def crowded(self, chat: int) -> bool:
        """Группа близко к лимиту: необязательные правки вроде таймера лучше пропустить."""
        sent = self._sent[chat]
        while sent and sent[0] <= time.monotonic() - MINUTE:
            sent.popleft()
        return len(sent) >= SPARE

    async def __call__(self, method: TelegramMethod) -> Any:
        failures = 0
        while True:
            chat = getattr(method, "chat_id", None)
            if isinstance(chat, int) and chat < 0 and type(method).__name__.startswith(("Send", "Edit")):
                self._sent[chat].append(time.monotonic())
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
