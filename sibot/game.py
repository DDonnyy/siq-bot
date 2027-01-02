"""Одна игра в одном чате: лобби и сценарий от первого раунда до победителя."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import html
import itertools
import logging
import math
import random
import secrets
import time
from collections import deque
from dataclasses import asdict, dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, Callable

from aiogram.exceptions import (TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramNotFound)
from aiogram.methods import (DeleteMessage, DeleteMessages, EditMessageReplyMarkup, EditMessageText,
                             EditMessageWidgetData, SendAnimation, SendDocument, SendMessage, SendPhoto,
                             SendRichMessage, SendVideo, SendVoice, SendWidget)
from aiogram.types import (BufferedInputFile, ForceReply, FSInputFile, InlineKeyboardButton as Btn,
                           InlineKeyboardMarkup, InputRichMessage, Message)

from . import grid, looks, pult, rules, tv
from .library import Media, StoredPack
from .pack import Item, Question, Round, Theme

if TYPE_CHECKING:
    from .hub import Hub

log = logging.getLogger(__name__)
TIMEOUT = object()
CAPTION, TEXT, BUTTONS = 1024, 3900, 100  # лимиты Телеграма (у текста с запасом)
READING_SPEED = 20  # символов в секунду, как в SIGame
CHOOSE_TIME, STAKE_TIME, HIDDEN_TIME = 60, 60, 60
MEDIA_CAP = 90  # дольше этого конца медиа не ждём
RIGHT_PAUSE = 6  # потом ответ удаляется из чата, надо успеть прочитать
TICK = 5  # как часто обновлять таймер на кнопке: чаще Телеграм в группах не любит
_stage_ids = itertools.count(secrets.randbelow(10 ** 6))


def reading_time(q: Question, chars: int) -> float:
    """Сколько секунд до кнопки «Ответить», чтобы все успели прочитать вопрос и рассмотреть картинку."""
    return min(15.0, max(3.0, chars / 15) + (3 if any(i.type == "image" for i in q.content) else 0))


class SkipQuestion(Exception): ...
class NextRound(Exception): ...
class StopGame(Exception): ...


class Alert(str):
    """Ответ на нажатие, который надо показать окном, а не всплывашкой."""


def esc(text: object) -> str:
    return html.escape(str(text), quote=False)


def cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def size(text: str) -> int:
    """Длина так, как её считает Телеграм: в UTF-16, эмодзи — за два."""
    return len(text.encode("utf-16-le")) // 2


def num(value: int) -> str:
    return f"{value:,}".replace(",", " ").replace("-", "−")


def signed(value: int) -> str:
    return ("+" if value > 0 else "") + num(value)


@dataclass
class Player:
    id: int
    name: str
    score: int = 0
    right: int = 0
    wrong: int = 0

    @property
    def link(self) -> str:
        return f'<a href="tg://user?id={self.id}">{esc(self.name)}</a>'


class Stage:
    """Один момент ожидания: какие кнопки и сообщения сейчас что-то значат."""

    def __init__(self, game: "Game"):
        self.game, self.id = game, str(next(_stage_ids))
        self.actions: dict[str, Callable[[int, str], Any]] = {}
        self.on_text: Callable[[int, str, bool], Any] | None = None  # (кто, текст, в личке ли)
        self.dm: Callable[[int], Any] | None = None  # прислать игроку в личку то, что от него ждут
        self.reset()

    def reset(self) -> None:
        self.future: asyncio.Future = asyncio.get_running_loop().create_future()

    def finish(self, value: Any = None) -> None:
        if not self.future.done():
            self.future.set_result(value)

    def button(self, text: str, action: str, arg: object = "", style: str | None = None) -> Btn:
        return Btn(text=text, callback_data=f"s:{self.id}:{action}:{arg}", style=style)


def keyboard(*rows: list[Btn]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[r for r in rows if r])


NEW_GAME = Btn(text="🎲 Новая игра", callback_data="g::new:")


class Game:
    TIME_SCALE = 1.0  # тесты ускоряют время

    def __init__(self, hub: "Hub", chat_id: int, thread_id: int | None = None):
        self.hub, self.chat_id, self.thread_id = hub, chat_id, thread_id
        self.id = secrets.token_hex(4)
        self.status = "lobby"  # lobby | running | suspended | over
        self.settings = rules.defaults()
        self.pack: StoredPack | None = None
        self.host: Player | None = None
        self.auto = False  # играем без ведущего, бот проверяет сам
        self.players: dict[int, Player] = {}
        self.gone: dict[int, Player] = {}  # кто вышел: вернётся с тем же счётом
        self.chooser: int | None = None
        self.round_index = 0
        self.played: set[tuple[int, int, int]] = set()
        self.round_left: float | None = None

        self.lobby_message: int | None = None
        self.preparing = ""
        self.view = "main"
        self.limits = hub.tg.limits  # сколько отказов Телеграма было до игры
        self.editing: tuple[int, int] | None = None  # (кто правит, чей счёт)
        self.stage: Stage | None = None
        self.paused = False
        self.in_question = False
        self.interrupt: Exception | None = None
        self.wake = asyncio.Event()
        self.task: asyncio.Task | None = None
        self.used_options: set[str] = set()  # варианты, на которых уже ошиблись
        self.price = 0
        self.card: int | None = None  # карточка вопроса у ведущего, если пульт без виджета
        self.card_text = ""
        self.pult: int | None = None  # виджет-пульт в личке ведущего
        self.pult_state: dict = {}
        self.card_now: tuple = ("", None, "", None)  # что сейчас на пульте: статус, стадия, кнопки, секунды
        self._pult_task: asyncio.Task | None = None
        self.board_message: Message | None = None  # сообщение, под которым идёт таймер
        self._paint: dict[int, tuple[Message, Any]] = {}
        self._painter: asyncio.Task | None = None
        self.trash: list[int] = []  # свои сообщения в группе, которые уберём к следующему вопросу
        self.recap: list[str] = []  # чем кончился прошлый вопрос
        self.recap_answer = ""
        self.hinted: set[int] = set()  # кому уже подсказали /join
        self._background: set[asyncio.Task] = set()

    # --- сохранение ----------------------------------------------------------

    def dump(self) -> dict:
        return {
            "id": self.id, "chat": self.chat_id, "thread": self.thread_id, "settings": self.settings,
            "pack": self.pack.id if self.pack else None, "auto": self.auto,
            "host": asdict(self.host) if self.host else None,
            "players": [asdict(p) for p in self.players.values()], "chooser": self.chooser,
            "gone": [asdict(p) for p in self.gone.values()],
            "round": self.round_index, "played": sorted(self.played), "round_left": self.round_left,
            "trash": self.trash, "pult": self.pult,
        }

    @classmethod
    def restore(cls, hub: "Hub", data: dict) -> "Game":
        game = cls(hub, data["chat"], data["thread"])
        game.id, game.status = data["id"], "suspended"
        game.settings.update({k: v for k, v in data["settings"].items() if k in game.settings})
        game.pack = hub.library.load(data["pack"])
        game.auto = data["auto"]
        game.host = Player(**data["host"]) if data["host"] else None
        game.players = {p["id"]: Player(**p) for p in data["players"]}
        game.gone = {p["id"]: Player(**p) for p in data.get("gone", [])}
        game.chooser, game.round_index = data["chooser"], data["round"]
        game.played = {tuple(p) for p in data["played"]}
        game.round_left = data["round_left"]
        game.trash, game.pult = data.get("trash", []), data.get("pult")
        return game

    # --- отправка --------------------------------------------------------------

    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._background.add(task)

        def done(t: asyncio.Task) -> None:
            self._background.discard(t)
            if not t.cancelled() and t.exception():
                log.error("фоновая задача", exc_info=t.exception())
        task.add_done_callback(done)
        return task

    async def _post(self, method) -> Message:
        """Отправка с памятью: что пришло в группу по ходу игры, потом уберёт sweep()."""
        message = await self.hub.tg(method)
        if self.status == "running" and self.settings["clean"] and message.chat.id == self.chat_id:
            self.trash.append(message.message_id)
        return message

    def sweep(self, keep: Message | None = None) -> None:
        """Удаляет из группы всё, что бот написал про прошлый вопрос."""
        kept = keep.message_id if keep else None
        old, self.trash = [m for m in self.trash if m != kept], [m for m in self.trash if m == kept]

        async def remove() -> None:
            for i in range(0, len(old), 100):
                await self.hub.tg.soft(DeleteMessages(chat_id=self.chat_id, message_ids=old[i:i + 100]))
        if old:
            self.spawn(remove())

    def drop(self, message: Message | None) -> None:
        """Сообщение отработало — убрать, если чистка включена."""
        if message and self.settings["clean"]:
            self.spawn(self.delete(message))

    # --- таймер на кнопке --------------------------------------------------------

    def paint(self, message: Message | None, kb=None) -> None:
        """Меняет кнопки в фоне и по очереди; если Телеграм не успевает, остаётся только последний вид."""
        if message is None:
            return
        self._paint[message.message_id] = (message, kb)

        async def work() -> None:
            while self._paint:
                await self.set_kb(*self._paint.pop(next(iter(self._paint))))
        if self._painter is None or self._painter.done():
            self._painter = self.spawn(work())

    async def paint_now(self, message: Message, kb) -> bool:
        self._paint.pop(message.message_id, None)
        if self._painter and not self._painter.done():
            await asyncio.wait({self._painter})
        return await self.set_kb(message, kb)

    async def countdown(self, stage: Stage, seconds: float, tick: Callable[[int], Any], step: int = TICK,
                        last: int = 0) -> Any:
        """wait(), который каждые step секунд, а последние last — каждую, зовёт tick(сколько осталось)."""
        left = seconds
        while True:
            if self.hub.tg.limits != self.limits:  # Телеграм просил реже — до конца игры не частим
                last = 0
            mark = math.ceil(left) - 1 if left <= last else max((math.ceil(left / step) - 1) * step, last)
            if mark <= 0:
                return await self.wait(stage, left)
            result = await self.wait(stage, left - mark)
            if result is not TIMEOUT:
                return result
            left = mark
            if not self.hub.tg.crowded(self.chat_id):  # иначе Телеграм задержит и саму кнопку
                tick(mark)

    async def wait_answer(self, stage: Stage, player: Player, seconds: float) -> Any:
        """Ждёт ответа и показывает под вопросом, сколько на него осталось."""
        target = self.board_message

        def tick(left: float) -> None:
            self.paint(target, keyboard([stage.button(f"⌨️ {cut(player.name, 24)} · {math.ceil(left)} с", "n")]))
        tick(seconds)
        result = await self.countdown(stage, seconds, tick)
        self.paint(target)
        return result

    def _where(self, chat: int | None) -> dict:
        chat = chat or self.chat_id
        return {"chat_id": chat, "message_thread_id": self.thread_id if chat == self.chat_id else None}

    def _rich(self, html: str | None) -> InputRichMessage | None:
        return InputRichMessage(html=html, skip_entity_detection=True) if html and self.settings["look"] != "plain" else None

    async def send(self, text: str, kb=None, chat: int | None = None, rich: str | None = None,
                   screen: Callable[[], bytes | None] | None = None, caption: str = "") -> Message:
        """screen — нарисовать картинку (к ней caption), rich — та же мысль карточкой, text — обычным текстом.

        Чего не вышло или Телеграм не принял, то заменяется следующим по списку.
        """
        if screen and self.settings["look"] == "tv" and (message := await self._send_screen(screen, caption, kb, chat)):
            return message
        if card := self._rich(rich):
            try:
                return await self._post(SendRichMessage(rich_message=card, reply_markup=kb, **self._where(chat)))
            except TelegramBadRequest as e:
                log.warning("карточка не отправилась: %s", e)
        chunks = _chunks(text)
        for chunk in chunks[:-1]:
            await self._post(SendMessage(text=chunk, **self._where(chat)))
        return await self._post(SendMessage(text=chunks[-1], reply_markup=kb, **self._where(chat)))

    async def _send_screen(self, screen: Callable, caption: str, kb, chat: int | None) -> Message | None:
        if size(caption) > CAPTION:
            return None
        try:
            data = await asyncio.to_thread(screen)
        except Exception:
            log.exception("картинка не нарисовалась")
            return None
        return await self._try_file(SendPhoto(photo=BufferedInputFile(data, "tv.jpg"), caption=caption or None,
                                              reply_markup=kb, **self._where(chat))) if data else None

    async def dm(self, user: int, text: str, kb=None) -> Message | None:
        """В личку; None, если человек ещё не открывал бота."""
        try:
            return await self.send(text, kb, chat=user)
        except (TelegramForbiddenError, TelegramBadRequest):
            return None

    async def edit(self, message: Message | int | None, text: str, kb=None, chat: int | None = None,
                   rich: str | None = None) -> bool:
        if message is None:
            return False
        mid = message if isinstance(message, int) else message.message_id
        if card := self._rich(rich):
            try:
                return await self.hub.tg(EditMessageText(
                    chat_id=chat or self.chat_id, message_id=mid, rich_message=card, reply_markup=kb,
                    parse_mode=None, link_preview_options=None)) is not None
            except TelegramBadRequest as e:
                if "not modified" in str(e):
                    return False
                log.warning("карточка не изменилась: %s", e)
            except TelegramAPIError as e:
                log.debug("карточка: %s", e)
                return False
        return await self.hub.tg.soft(EditMessageText(
            chat_id=chat or self.chat_id, message_id=mid, text=cut(text, TEXT), reply_markup=kb)) is not None

    async def set_kb(self, message: Message | None, kb=None) -> bool:
        if message is None:
            return False
        return await self.hub.tg.soft(EditMessageReplyMarkup(
            chat_id=message.chat.id, message_id=message.message_id, reply_markup=kb)) is not None

    async def delete(self, message: Message | None) -> None:
        if message and message.chat.id == self.chat_id and message.message_id in self.trash:
            self.trash.remove(message.message_id)
        if message and not await self.hub.tg.soft(DeleteMessage(
                chat_id=message.chat.id, message_id=message.message_id)):
            await self.set_kb(message)

    async def send_media(self, item: Item, caption: str = "", kb=None,
                         chat: int | None = None) -> tuple[Message, float]:
        if not item.is_ref:  # ссылка на внешний ресурс
            return await self.send("\n".join(filter(None, [caption, esc(item.value)])), kb, chat), 0
        media = self.pack.get(item)
        if media is None:
            return await self.send("\n".join(filter(None, [caption, "⚠️ <i>Этого файла в паке нет или он битый</i>"])),
                                   kb, chat), 0
        path = self.pack.path(media)
        return await self._send_file(media, media.path, lambda: FSInputFile(path, path.name), caption, kb, chat), \
            media.duration

    async def send_picture(self, item: Item, screen: tuple[str, str], text: str, caption: str, full: str,
                           kb=None, chat: int | None = None) -> Message | None:
        """Картинка вопроса на экране «Своей игры». None — оформить нельзя, шлём как есть.

        Текст рисуется под картинкой (подпись caption), а если не влез — остаётся в подписи full.
        """
        media = self.pack.get(item) if item.is_ref else None
        if self.settings["look"] != "tv" or media is None or media.kind != "photo":
            return None
        for drawn, label in ([(text, caption)] if text else []) + [("", full)]:
            draw = partial(tv.picture, self.pack.path(media), *screen, drawn)
            key = f"tv:{media.path}:" + hashlib.sha256("\0".join([*screen, drawn]).encode()).hexdigest()[:16]
            data = None
            if key not in self.pack.file_ids:
                try:
                    data = await asyncio.to_thread(draw)
                except Exception:
                    log.exception("картинка не нарисовалась")
                if data is None:
                    continue

            def fresh() -> BufferedInputFile:
                return BufferedInputFile(data or draw(), "tv.jpg")
            return await self._send_file(Media("", "photo"), key, fresh, label, kb, chat)
        return None

    async def _send_file(self, media: Media, key: str, fresh: Callable, caption: str, kb, chat) -> Message:
        common = {"caption": caption or None, "reply_markup": kb, **self._where(chat)}
        size = {"width": media.width or None, "height": media.height or None}
        seconds = max(1, round(media.duration))
        make = {
            "photo": lambda f: SendPhoto(photo=f, **common),
            "video": lambda f: SendVideo(video=f, duration=seconds, supports_streaming=True, **size, **common),
            "animation": lambda f: SendAnimation(animation=f, duration=seconds, **size, **common),
            "voice": lambda f: SendVoice(voice=f, duration=seconds, **common),
        }[media.kind]
        message = None
        if key in self.pack.file_ids:  # уже загружали — отправится мгновенно
            message = await self._try_file(make(self.pack.file_ids[key]))
        if message is None:
            message = await self._try_file(make(fresh()))
            if message is None:  # например, в чате запрещены голосовые
                return await self._post(SendDocument(document=fresh(), **common))
            sent = getattr(message, media.kind, None)
            sent = sent[-1] if isinstance(sent, list) and sent else sent
            if sent:
                self.pack.remember(key, sent.file_id)
        return message

    async def _try_file(self, method) -> Message | None:
        try:
            return await self._post(method)
        except TelegramBadRequest as e:
            log.warning("файл не отправился: %s", e)
            return None

    async def show(self, items: list[Item], header: str = "", footer: str = "", kb=None,
                   screen: tuple[str, str] | None = None) -> tuple[Message | None, float, int]:
        """Показывает контент в чат. → (последнее сообщение, секунд до конца медиа, символов текста).

        screen — (тема, цена): текст и картинки показать экраном «Своей игры».
        """
        groups: list[list[Item]] = [[]]
        for i, item in enumerate(items):
            groups[-1].append(item)
            if item.wait and i < len(items) - 1:
                groups.append([])
        message, playing, chars = None, 0.0, 0
        for i, group in enumerate(groups):
            last = i == len(groups) - 1
            texts = [i.value.strip() for i in group if i.type == "text"]
            texts += [f"🌐 {i.value}" for i in group if i.type == "html" and not i.is_ref]
            files = [i for i in group if i.type in ("image", "audio", "video")]
            chars = sum(map(len, texts))
            body = [header if i == 0 else "", *map(esc, texts), footer if last else ""]
            text = "\n\n".join(filter(None, body))
            playing = max([it.duration or 0 for it in group], default=0)
            fits = size(text) <= CAPTION
            short = "\n\n".join(filter(None, [body[0], body[-1]]))  # подпись, когда текст вопроса на картинке
            # Ссылку на картинке не нажать, такой вопрос остаётся текстом.
            drawn = "" if any("://" in t for t in texts) else "\n".join(texts)
            if files and not fits:
                await self.send(text)
            for n, item in enumerate(files):
                final = n == len(files) - 1
                label, buttons = text if final and fits else "", kb if final and last else None
                framed = await self.send_picture(item, screen, drawn if label else "", short, label, buttons) \
                    if screen and item.type == "image" else None
                message, seconds = (framed, 0) if framed else await self.send_media(item, label, buttons)
                playing = max(playing, item.duration or seconds)
            if not files and text:
                rich = looks.question(body[0], body[1:-1], body[-1]) if size(text) <= TEXT else None
                message = await self.send(text, kb if last else None, rich=rich, caption=short,
                                          screen=partial(tv.question, *screen, drawn) if screen and drawn else None)
            if not last:
                await self.sleep(min(playing, MEDIA_CAP) or max(2, chars / READING_SPEED))
        return message, min(playing, MEDIA_CAP), chars + len(footer)

    # --- ожидание --------------------------------------------------------------

    @contextlib.contextmanager
    def open_stage(self):
        stage = Stage(self)
        self.stage = self.hub.stages[stage.id] = stage
        try:
            yield stage
        finally:
            self.hub.stages.pop(stage.id, None)
            if self.stage is stage:
                self.stage = None

    async def wait(self, stage: Stage, seconds: float | None) -> Any:
        """Результат стадии или TIMEOUT. На паузе таймер стоит."""
        loop = asyncio.get_running_loop()
        left = None if seconds is None else seconds * self.TIME_SCALE
        while True:
            if self.interrupt:
                error, self.interrupt = self.interrupt, None
                raise error
            if stage.future.done():
                return stage.future.result()
            if left is not None and left <= 0 and not self.paused:
                return TIMEOUT
            self.wake.clear()
            started, frozen = loop.time(), self.paused
            waker = asyncio.create_task(self.wake.wait())
            try:
                await asyncio.wait({stage.future, waker}, timeout=None if frozen else left,
                                   return_when=asyncio.FIRST_COMPLETED)
            finally:
                waker.cancel()
            if not frozen:
                spent = loop.time() - started
                if left is not None:
                    left -= spent
                if self.round_left is not None:
                    self.round_left -= spent / self.TIME_SCALE

    async def sleep(self, seconds: float) -> None:
        with self.open_stage() as stage:
            await self.wait(stage, seconds)

    def stop_with(self, error: Exception) -> None:
        self.interrupt = error
        self.paused = False
        self.wake.set()

    def set_pause(self, paused: bool) -> None:
        self.paused = paused
        self.wake.set()
        status, stage, kind, _ = self.card_now  # время на пульте на паузе не идёт
        self.spawn(self.update_card(status, stage, kind))

    # --- кто есть кто ------------------------------------------------------------

    def is_host(self, user: int) -> bool:
        return self.host is not None and self.host.id == user

    @property
    def oral(self) -> bool:
        """Отвечают вслух: услышать ответ может только живой ведущий."""
        return bool(self.settings["oral"] and self.host and not self.auto)

    def remove_player(self, user: int) -> Player:
        """Игрок вышел или удалён. Если он как раз выбирал вопрос, ход сразу получает другой."""
        player = self.gone[user] = self.players.pop(user)
        if self.status == "running" and self.chooser == user and self.players and not self.in_question:
            self.spawn(self.send(f"👉 Теперь выбирает {self.current_chooser().link}"))
        return player

    def join_hint(self, user: int) -> Alert | None:
        """Зрителю один раз за игру подскажем, как войти."""
        if self.is_host(user) or user in self.hinted:
            return None
        self.hinted.add(user)
        return Alert("Ты не в игре. Нажми «🙋 Войти» под сообщением о раунде или напиши /join.")

    def ranking(self) -> list[Player]:
        return sorted(self.players.values(), key=lambda p: -p.score)

    def scores(self) -> str:
        return "\n".join(f"{'👉' if p.id == self.chooser else '▫️'} {esc(p.name)} — <b>{num(p.score)}</b>"
                         for p in self.ranking())

    def score_screen(self, title: str, medals: bool = False) -> Callable[[], bytes | None]:
        """Таблица счёта на этот момент — рисуется позже, в другом потоке."""
        places = itertools.chain("🥇🥈🥉" if medals else "123", map(str, itertools.count(4)))
        return partial(tv.scores, title, [
            ("👉" if p.id == self.chooser and not medals else m, p.name, p.score) for m, p in zip(places, self.ranking())])

    def current_chooser(self) -> Player:
        if not self.players:
            raise StopGame
        if self.chooser not in self.players:
            self.chooser = random.choice(list(self.players))
        return self.players[self.chooser]

    # --- сценарий ----------------------------------------------------------------

    def start(self) -> None:
        self.status, self.paused, self.interrupt = "running", False, None
        self.task = asyncio.create_task(self.run())

    async def run(self) -> None:
        try:
            rounds = self.pack.pack.rounds
            while self.round_index < len(rounds):
                rnd = rounds[self.round_index]
                try:
                    if rnd.final and self.settings["mode"] != "quiz":
                        await self.final_round(rnd)
                    else:
                        await self.table_round(rnd)
                except NextRound:
                    await self.send("⏩ Раунд завершён.")
                self.round_index += 1
                self.round_left = None
                self.hub.save(self)
                if self.round_index < len(rounds):
                    await self.send(f"🏆 <b>Счёт после раунда</b>\n\n{self.scores()}",
                                    rich=looks.scores(self, "🏆 Счёт после раунда"),
                                    screen=self.score_screen("Счёт после раунда"), caption="🏆 <b>Счёт после раунда</b>")
                    with contextlib.suppress(NextRound):  # второе нажатие «След. раунд» ещё один раунд не съест
                        await self.sleep(4)
            await self.finish()
        except StopGame:
            await self.finish()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("игра %s остановилась", self.id)
            self.status = "suspended"
            self.hub.save(self)
            with contextlib.suppress(Exception):
                await self.send("⚠️ Что-то сломалось, но счёт сохранён.", keyboard(
                    [Btn(text="▶️ Продолжить игру", callback_data=f"c:{self.id}:go:")]))

    async def finish(self) -> None:
        self.status = "over"
        self.hub.forget(self)
        medals = itertools.chain("🥇🥈🥉", itertools.repeat("▫️"))
        lines = [f"{m} {esc(p.name)} — <b>{num(p.score)}</b>  <i>(✅ {p.right} · ❌ {p.wrong})</i>"
                 for m, p in zip(medals, self.ranking())]
        with contextlib.suppress(TelegramAPIError):
            await self.send("🎉 <b>Игра окончена!</b>\n\n" + ("\n".join(lines) or "Никто не играл."), keyboard([NEW_GAME]),
                            rich=looks.results(self), screen=self.score_screen("🎉 Итоги игры", medals=True),
                            caption="🎉 <b>Игра окончена!</b>\n\n" + "\n".join(
                                f"{esc(p.name)}: ✅ {p.right} · ❌ {p.wrong}" for p in self.ranking()))
        self.sweep()
        await self.close_pult()

    async def table_round(self, rnd: Round) -> None:
        number = self.round_index
        fresh = not any(r == number for r, _, _ in self.played)
        if fresh:
            if number and self.players:  # начинает отстающий
                self.chooser = min(self.players.values(), key=lambda p: p.score).id
            self.round_left = self.settings["round_time"] * 60 or None
            themes = [esc(t.name) + (f" — <i>{esc(t.comments)}</i>" if t.comments else "") for t in rnd.themes]
            title = f"🎬 Раунд {number + 1}: {esc(rnd.name)}"
            comment = f"\n<i>{esc(rnd.comments)}</i>" if rnd.comments else ""
            await self.send(f"<b>{title}</b>{comment}\n\n" + "\n".join(f"• {t}" for t in themes),
                            keyboard(*self.hub.chat_buttons(self)), rich=looks.round_intro(title, esc(rnd.comments), themes),
                            screen=partial(tv.round_intro, f"РАУНД {number + 1}", rnd.name, [t.name for t in rnd.themes]),
                            caption=f"<b>{title}</b>{comment}" + "".join(
                                f"\n• {esc(t.name)} — <i>{esc(t.comments)}</i>" for t in rnd.themes if t.comments))
            await self.sleep(5)
        while left := [(t, q) for t, theme in enumerate(rnd.themes) for q in range(len(theme.questions))
                       if (number, t, q) not in self.played]:
            if self.round_left is not None and self.round_left <= 0:
                await self.send("⏳ Время раунда вышло!")
                return
            self.current_chooser()
            if self.settings["mode"] in ("simple", "quiz"):
                t, q = left[0]
            else:
                t, q = await self.choose_question(rnd, left)
            self.played.add((number, t, q))
            await self.guarded(rnd, rnd.themes[t], rnd.themes[t].questions[q])
            if self.settings["mode"] == "turns" and self.chooser in self.players:
                ids = list(self.players)
                self.chooser = ids[(ids.index(self.chooser) + 1) % len(ids)]
            self.hub.save(self)

    async def guarded(self, rnd: Round, theme: Theme, q: Question, hidden: list[Player] | None = None) -> None:
        """Играет вопрос так, чтобы пропуск или сбой не ломали игру."""
        self.in_question, self.used_options, self.price = True, set(), q.price
        self.sweep()
        self.board_message, self.recap = None, []
        self.recap_answer = cut(q.right_text(), 100) if q.answer_type != "point" else ""
        if isinstance(self.interrupt, SkipQuestion):
            self.interrupt = None
        try:
            if hidden is not None:
                await self.play_for_all(theme, q, hidden, stakes=True)
            else:
                await self.play(rnd, theme, q)
        except SkipQuestion:
            self.in_question = False
            await self.send("⏭ Ведущий пропустил вопрос.")
            await self.show_answer(q)
            await self.sleep(RIGHT_PAUSE)
        except (NextRound, StopGame, TelegramForbiddenError):
            raise
        except Exception:
            log.exception("вопрос %s / %s", theme.name, q.price)
            await self.send("⚠️ С этим вопросом что-то не так, идём дальше.")
        finally:
            self.in_question = False
            if isinstance(self.interrupt, SkipQuestion):
                self.interrupt = None

    # --- табло -------------------------------------------------------------------

    async def choose_question(self, rnd: Round, left: list[tuple[int, int]]) -> tuple[int, int]:
        chooser = self.current_chooser()
        open_cells = set(left)
        # Большие табло не влезают в 100 кнопок — тогда сначала тема, потом цена.
        flat = sum(len(t.questions) + 1 for t in rnd.themes) <= BUTTONS and len(rnd.themes) <= 12

        def board(stage: Stage, theme: int | None = None) -> InlineKeyboardMarkup:
            rows: list[list[Btn]] = []
            for t, th in enumerate(rnd.themes):
                if theme is not None and t != theme:
                    continue
                cells = [q for q in range(len(th.questions)) if (t, q) in open_cells]
                if not cells:
                    continue
                if not flat and theme is None:
                    rows.append([stage.button(cut(th.name, 50), "t", t)])
                    continue
                rows.append([stage.button(cut(th.name, 60), "n")])
                shown = range(len(th.questions)) if flat else cells[:BUTTONS - 5]
                line = [stage.button(str(th.questions[i].price), "q", f"{t}.{i}") if (t, i) in open_cells
                        else stage.button("·", "n") for i in shown]
                rows += [line[i:i + 8] for i in range(0, len(line), 8)]
            if theme is not None:
                rows.append([stage.button("← Все темы", "b")])
            return keyboard(*(rows if flat or theme is not None else rows[:BUTTONS]))

        with self.open_stage() as stage:
            def pick(user: int, arg: str):
                if user != self.chooser and not self.is_host(user):
                    return None
                t, q = map(int, arg.split("."))
                if (t, q) in open_cells:
                    stage.finish((t, q))

            async def open_theme(user: int, arg: str):
                if user == self.chooser or self.is_host(user):
                    await self.set_kb(message, board(stage, int(arg) if arg else None))

            stage.actions = {"q": pick, "t": open_theme, "b": open_theme, "n": lambda u, a: None}
            timer = f" · ⏳ {max(1, round(self.round_left / 60))} мин" if self.round_left is not None else ""
            text = (f"📋 <b>{esc(rnd.name)}</b> · осталось {len(left)}{timer}\n\n{self.scores()}\n\n"
                    f"Выбирает {chooser.link}")
            recap = ""
            if self.recap or self.recap_answer:
                recap = "\n\n<i>Прошлый вопрос: " + (" · ".join(self.recap) or "никто не ответил") + \
                    (f"\nОтвет: {esc(self.recap_answer)}" if self.recap_answer else "") + "</i>"
            text += recap
            prices = [(th.name, [q.price if (t, i) in open_cells else None for i, q in enumerate(th.questions)])
                      for t, th in enumerate(rnd.themes)]
            message = await self.send(
                text, board(stage), screen=partial(tv.board, prices), caption=text,
                rich=looks.scores(self, f"📋 {esc(rnd.name)} · осталось {len(left)}{timer}", f"Выбирает {chooser.link}{recap}"))
            self.sweep(keep=message)
            self.spawn(self.update_card(f"Выбирает {esc(chooser.name)}", seconds=CHOOSE_TIME, fresh=True))
            choice = await self.wait(stage, CHOOSE_TIME)
        await self.delete(message)
        if choice is TIMEOUT:
            choice = random.choice(left)
        return choice

    # --- вопрос ------------------------------------------------------------------

    def title(self, theme: Theme, q: Question, note: str = "") -> str:
        rnd = self.pack.pack.rounds[self.round_index]
        price = f" · <b>{num(self.price)}</b>" if self.price else ""
        done = sum(1 for r, _, _ in self.played if r == self.round_index)
        count = "" if rnd.final else f" · {done}/{sum(len(t.questions) for t in rnd.themes)}"
        return f"❓ <b>{esc(theme.name)}</b>{price}{count}" + (f"\n{note}" if note else "")

    async def play(self, rnd: Round, theme: Theme, q: Question) -> None:
        kind = q.type or ("stakeAll" if rnd.final else
                          {"quiz": "forAll", "turns": "noRisk"}.get(self.settings["mode"], ""))
        if theme.comments and theme.questions[0] is q:
            await self.send(f"💬 <i>{esc(theme.comments)}</i>")
        if kind == "stake":
            await self.play_stake(theme, q)
        elif kind in ("secret", "secretPublicPrice", "secretNoQuestion"):
            await self.play_secret(rnd, theme, q, kind)
        elif kind == "noRisk":
            self.price = q.price * 2
            player = self.current_chooser()
            await self.play_direct(theme, q, player, risky=False,
                                   note=f"🛟 Вопрос без риска: играет {player.link}, цена удвоена")
        elif kind in ("forAll", "stakeAll"):
            await self.play_for_all(theme, q, list(self.players.values()), stakes=kind == "stakeAll")
        else:
            await self.play_button(theme, q)

    def options_text(self, q: Question) -> str:
        if q.answer_type != "select":
            return ""
        return "\n".join(f"<b>{esc(label)}.</b> {esc(q.option_text(label) or '🖼')}" for label, _ in q.options)

    async def show_question(self, theme: Theme, q: Question, note: str = "", kb=None):
        await self.send_card(theme, q)
        for label, items in q.options:  # варианты-картинки
            for item in items:
                if item.type != "text":
                    name = f"<b>{esc(label)}</b>"
                    if item.type != "image" or not await self.send_picture(item, (label, ""), "", "", name):
                        await self.send_media(item, name)
        return await self.show(q.content, self.title(theme, q, note), self.options_text(q), kb,
                               screen=(theme.name, num(self.price) if self.price else ""))

    async def play_button(self, theme: Theme, q: Question) -> None:
        """Обычный вопрос: медиа доиграло → кнопка открылась → отвечает первый."""
        tried: set[int] = set()
        passed: set[int] = set()  # пас — до конца вопроса
        blocked: dict[int, float] = {}
        message, note = None, ""
        window = (q.duration + 5) if q.duration else self.settings["think"]  # +5 с на сеть
        first = True
        while any(p not in tried | passed for p in self.players):
            player, message = await self.buzz(theme, q, tried, passed, blocked, window, message, note, first)
            first = False
            if player is None:
                break
            factor, message, answer = await self.ask(q, player)
            text = self.score(player, factor, answer)
            tried.add(player.id)
            if factor > 0:
                self.chooser = player.id
                await self.verdict(message, text)
                break
            if any(p not in tried | passed for p in self.players):
                note = text + "\n\nКто ещё ответит?"
            else:
                await self.verdict(message, text)
        await self.after_question(q)

    async def buzz(self, theme, q, tried, passed, blocked, window, message, note,
                   first) -> tuple[Player | None, Message | None]:
        """Кто нажал первым. → (игрок или None, сообщение с кнопкой)."""
        loop = asyncio.get_running_loop()
        pressed: list[int] = []
        opened = not first

        with self.open_stage() as stage:
            def rows(left: float = 0) -> InlineKeyboardMarkup:
                # Все три кнопки всегда на своих местах, меняется только нижняя: под пальцем ничего не прыгает.
                timer = stage.button(f"⏱ {math.ceil(left)} с" if left else "⏱", "n")
                # Счётчик пасов меняется вместе с таймером: лишних правок Телеграм не любит.
                skip_button = stage.button(f"🙈 Пас · {len(passed)}" if passed else "🙈 Пас", "p")
                hidden = self.settings["false_start"] < 0
                return keyboard([timer, skip_button], [
                    stage.button("🔴 ОТВЕТИТЬ", "a", style="danger") if opened
                    else stage.button("⏳ Кнопка появится здесь", "n") if hidden else stage.button("⏳ Рано…", "a")])

            def tick(left: float) -> None:
                self.paint(message, rows(left))

            # Штраф за фальстарт идёт с открытия кнопки: до него нажавший раньше времени заблокирован бессрочно.
            def press(user: int, _: str):
                if user not in self.players:
                    return self.join_hint(user)
                if user in tried:
                    return None
                if user in passed:
                    return "🙈 Ты спасовал, этот вопрос без тебя"
                block, wait = self.settings["false_start"], blocked.get(user, 0) - loop.time()
                if not opened or wait == math.inf:
                    if block <= 0:
                        return None
                    blocked[user] = math.inf
                    return f"🚫 Фальстарт! Твоя кнопка откроется на {block} с позже"
                if wait > 0:
                    return f"🚫 Фальстарт! Подожди ещё {math.ceil(wait / self.TIME_SCALE)} с"
                if user in pressed:
                    return None
                pressed.append(user)

                def win(winner: int) -> None:
                    if winner in self.players and not stage.future.done():
                        stage.finish(winner)
                if self.settings["buttons"] == "first":
                    win(user)
                elif len(pressed) == 1:
                    loop.call_later(0.3 * self.TIME_SCALE, lambda: win(random.choice(pressed)))
                return None

            def skip(user: int, _: str):
                if user not in self.players:
                    return self.join_hint(user)
                if user in tried or user in passed:
                    return None
                passed.add(user)
                if opened and all(p in tried or p in passed for p in self.players):
                    stage.finish(None)
                return "Пас"

            stage.actions = {"a": press, "p": skip}
            if first:
                message, playing, chars = await self.show_question(theme, q, kb=rows())
                reading = reading_time(q, chars)
                delay = max(playing, reading) if self.settings["media_wait"] else reading
                tick(delay)
                self.spawn(self.update_card("⏳ Кнопка ещё закрыта", seconds=delay))
                await self.countdown(stage, delay, tick, step=10, last=2)  # стадия живая и ловит фальстарты
                # Кнопку могли открыть раньше конца медиа — тогда добавим остаток к таймеру.
                window += max(0.0, playing - delay)
                opened = True
                if not await self.paint_now(message, rows(window)):
                    message = await self.send("🔴 Можно отвечать!", rows(window))
                until = loop.time() + self.settings["false_start"] * self.TIME_SCALE
                blocked.update(dict.fromkeys(blocked, until))
            else:
                message = await self.verdict(message, note, rows(window))
            self.spawn(self.update_card("🔴 Кто ответит?", seconds=window))
            if all(p in tried or p in passed for p in self.players):
                stage.finish(None)  # спасовали ещё до открытия кнопки
            user = await self.countdown(stage, window, tick, last=2)
        self.board_message = message
        self.paint(message)
        if user is TIMEOUT or user is None:
            return None, message
        return self.players.get(user), message

    async def play_direct(self, theme: Theme, q: Question, player: Player, risky: bool = True, note: str = "") -> None:
        """Отвечает один конкретный игрок, без кнопки."""
        self.chooser = player.id
        self.board_message, playing, chars = await self.show_question(theme, q, note)
        base = q.duration or self.settings["answer"]
        factor, message, answer = await self.ask(q, player, base + max(playing, min(10, chars / READING_SPEED)))
        await self.verdict(message, self.score(player, factor, answer, risky))
        await self.after_question(q)

    # --- ответ игрока ----------------------------------------------------------

    async def ask(self, q: Question, player: Player, seconds: float | None = None) -> tuple[float, Message | None, str]:
        """→ (множитель: >0 верно, 0 без последствий, −1 неверно; сообщение под вердикт; ответ)."""
        seconds = seconds or self.settings["answer"]
        if q.answer_type == "select":
            return await self.ask_option(q, player, seconds)
        if self.oral:
            return await self.ask_oral(q, player)
        if q.answer_type in ("point", "number"):
            return await self.ask_exact(q, player, seconds)
        return await self.ask_text(q, player, seconds)

    async def ask_option(self, q, player, seconds):
        with self.open_stage() as stage:
            def pick(user: int, arg: str):
                if user != player.id and not (self.oral and self.is_host(user)):
                    return None
                stage.finish(q.options[int(arg)][0])
            stage.actions = {"o": pick}
            hint = "\nНазови вариант вслух, нажать может и ведущий" if self.oral else ""
            message = await self.send(f"🔴 Отвечает {player.link} · {round(seconds)} с{hint}", keyboard(*[
                [stage.button(cut(f"{label}. {q.option_text(label)}", 60), "o", i)]
                for i, (label, _) in enumerate(q.options) if label not in self.used_options]))
            self.spawn(self.update_card(f"🔴 Отвечает {esc(player.name)}", seconds=seconds))
            label = await self.wait_answer(stage, player, seconds)
        if label is TIMEOUT:
            return -1.0, message, ""
        self.used_options.add(label)
        return (1.0 if label in q.right else -1.0), message, label

    def cell_reader(self, q: Question) -> tuple[Media, Callable[[str], str | None], Callable[[str], bool]]:
        media = self.pack.get(q.image())
        shape = grid.shape(media.width, media.height)

        def read(text: str) -> str | None:
            cell = grid.parse_cell(text, *shape)
            return grid.cell_name(cell) if cell else None

        def right(name: str) -> bool:
            return grid.is_hit(grid.parse_cell(name, *shape), q.point(), q.deviation, media.width, media.height)
        return media, read, right

    async def send_grid(self, q: Question, media: Media, caption: str, kb=None, chat: int | None = None) -> Message:
        path = self.pack.path(media)
        data = None if f"grid:{media.path}" in self.pack.file_ids else await asyncio.to_thread(grid.draw_grid, path)

        def fresh() -> BufferedInputFile:
            return BufferedInputFile(data or grid.draw_grid(path), "grid.jpg")
        return await self._send_file(Media("", "photo"), f"grid:{media.path}", fresh, caption, kb, chat)

    def exact(self, q: Question):
        """Чтение и автопроверка ответа для «точки» и «числа». → (сетка, прочитать, верно ли, подсказка)."""
        if q.answer_type == "point" and self.pack.get(q.image()):
            media, read, right = self.cell_reader(q)
            return media, read, right, "Напиши клетку, например Д7"

        def read_number(text: str) -> str | None:
            value = rules.parse_number(text)
            return None if value is None else f"{value:g}"
        return None, read_number, lambda a: rules.number_right(a, q.right, q.deviation), "Напиши число"

    async def ask_exact(self, q, player, seconds):
        media, read, right, hint = self.exact(q)
        with self.open_stage() as stage:
            def text(user: int, value: str, private: bool):
                if user != player.id or private:
                    return None
                answer = read(value)
                if answer is None:
                    return hint
                stage.finish(answer)
                return True
            stage.on_text = text
            prompt = f"🔴 Отвечает {player.link} · {round(seconds)} с\n{hint} — ответом на это сообщение"
            reply = ForceReply(selective=True, input_field_placeholder=hint)
            asked = await self.send_grid(q, media, prompt, reply) if media else await self.send(prompt, reply)
            self.spawn(self.update_card(f"🔴 Отвечает {esc(player.name)}", seconds=seconds))
            answer = await self.wait_answer(stage, player, seconds)
        self.drop(asked)
        if answer is TIMEOUT:
            return -1.0, None, ""
        return (1.0 if right(answer) else -1.0), None, answer

    def judge_rows(self, stage: Stage, peek: bool) -> InlineKeyboardMarkup:
        return keyboard(
            [stage.button("✅ Верно", "j", 1, "success"), stage.button("❌ Неверно", "j", -1, "danger")],
            [stage.button("½ цены", "j", 0.5), stage.button("×2", "j", 2), stage.button("🤷 Без штрафа", "j", 0)],
            [stage.button("👁 Ответ (только ведущему)", "e")] if peek else [])

    def group_rows(self, stage: Stage) -> InlineKeyboardMarkup | None:
        """Кнопки ведущего в группе — только если до его лички не достучаться."""
        return None if self.pult or self.card else self.judge_rows(stage, True)

    def judge_actions(self, stage: Stage, q: Question) -> dict:
        def judge(user: int, arg: str):
            if not self.is_host(user):
                return
            stage.finish(("judge", float(arg)))

        def peek(user: int, _: str):
            return Alert(cut(self.host_answer(q), 200)) if self.is_host(user) else None
        return {"j": judge, "e": peek}

    def host_answer(self, q: Question) -> str:
        """Ответ для ведущего: чтобы судить на слух, ему нужны клетки и допуск."""
        if q.answer_type == "point" and q.point() and q.image() and (media := self.pack.get(q.image())):
            cols, rows = grid.shape(media.width, media.height)
            cells = [grid.cell_name((c, r)) for r in range(rows) for c in range(cols)
                     if grid.is_hit((c, r), q.point(), q.deviation, media.width, media.height)]
            return ", ".join(cells)
        if q.answer_type == "number" and q.deviation:
            return f"{q.right_text()} (± {q.deviation:g})"
        return q.right_text() or "—"

    async def ask_oral(self, q, player):
        """Игрок говорит вслух, ведущий судит. Сообщения в чате ответом не считаются."""
        media = self.pack.get(q.image()) if q.answer_type == "point" and q.image() else None
        with self.open_stage() as stage:
            stage.actions = self.judge_actions(stage, q)
            head = f"🔴 Отвечает {player.link} — вслух!"
            if media:
                message = await self.send_grid(q, media, f"{head}\nНазови клетку, например Д7", self.group_rows(stage))
            else:
                message = await self.send(head, self.group_rows(stage))
            self.paint(self.board_message, keyboard([stage.button(f"🗣 Отвечает {cut(player.name, 24)}", "n")]))
            await self.update_card(f"🔴 Отвечает {esc(player.name)} вслух", stage, "j")
            _, factor = await self.wait(stage, None)
        self.paint(self.board_message)
        await self.update_card(f"{esc(player.name)}: {'✅' if factor > 0 else '❌' if factor < 0 else '🤷'}")
        if media:  # подпись к картинке вердиктом не заменить, он придёт отдельно
            await self.set_kb(message)
            message = None
        return factor, message, ""

    async def ask_text(self, q, player, seconds):
        with self.open_stage() as stage:
            if not self.auto:
                stage.actions = self.judge_actions(stage, q)

            def text(user: int, value: str, private: bool):
                if user != player.id or private:
                    return None
                stage.finish(("text", value))
                return True
            stage.on_text = text
            head = f"🔴 Отвечает {player.link}"
            message = None
            asked = await self.send(f"{head} · {round(seconds)} с\nПиши ответ на это сообщение 👇",
                                    ForceReply(selective=True, input_field_placeholder="Твой ответ"))
            await self.update_card(f"🔴 Отвечает {esc(player.name)}", stage, "j", seconds)
            result = await self.wait_answer(stage, player, seconds)
            self.drop(asked)
            if result is TIMEOUT:
                await self.update_card("⌛ Не успел ответить")
                return -1.0, None, ""
            answer = ""
            if result[0] == "text":
                answer = result[1]
                if self.auto:
                    return (1.0 if rules.looks_right(answer, q.right) else -1.0), None, answer
                stage.on_text = None
                stage.reset()
                shown = f"💬 {esc(player.name)}: «{esc(cut(answer, 300))}»"
                message = await self.send(f"{shown}\n\n🎤 Решает ведущий…", self.group_rows(stage))
                await self.update_card(shown, stage, "j")
                result = await self.host_decision(stage)
            await self.update_card(f"{esc(player.name)}: {'✅' if result[1] > 0 else '❌' if result[1] < 0 else '🤷'}")
            return result[1], message, answer

    async def host_decision(self, stage: Stage):
        """Ведущего ждём сколько нужно, но один раз напоминаем."""
        result = await self.wait(stage, 60)
        if result is TIMEOUT:
            await self.send(f"⏰ {self.host.link}, ждём твоего решения!")
            result = await self.wait(stage, None)
        return result

    @property
    def safe(self) -> int:
        """Несгораемая сумма: столько в каждой теме финала может поставить любой, даже с нулём."""
        rounds = self.pack.pack.rounds if self.pack else []
        return self.settings["final_safe"] if self.round_index < len(rounds) and rounds[self.round_index].final else 0

    def score(self, player: Player, factor: float, answer: str, risky: bool = True) -> str:
        """Начисляет очки и возвращает строку вердикта."""
        price = self.price
        delta = round(price * factor) if factor > 0 else -price if factor < 0 and risky and self.settings["penalty"] else 0
        if delta < 0 and self.safe:  # несгораемую часть ставки не списываем: ниже нуля финал не уводит
            delta = -min(price, max(0, player.score))
        player.score += delta
        if factor > 0:
            player.right += 1
        elif factor < 0:
            player.wrong += 1
        said = f" — «{esc(cut(answer, 200))}»" if answer else " — нет ответа" if factor < 0 and not self.oral else ""
        mark = "✅" if factor > 0 else "❌" if factor < 0 else "🤷"
        self.recap.append(f"{mark} {esc(player.name)}" + (f" {signed(delta)}" if delta else ""))
        gain = f"<b>{signed(delta)}</b> → {num(player.score)}" if delta else "без изменений"
        return f"{mark} {esc(player.name)}{said}\n{gain}"

    async def verdict(self, message: Message | None, text: str, kb=None) -> Message | None:
        """Пишет вердикт в уже висящее сообщение, а если нельзя — новым."""
        if message and not (message.photo or message.video or message.voice or message.animation) \
                and await self.edit(message, text, kb):
            return message
        return await self.send(text, kb)

    # --- карточка ведущего в личке ---------------------------------------------

    async def open_pult(self) -> bool:
        """Присылает ведущему пульт: виджет, а если Телеграм его не принял — обычные кнопки."""
        if not self.host:
            return False
        await self.close_pult()
        text, kb = self.hub.panel(self)
        if self.settings["pult"] == "widget" and not self.hub.no_widgets:
            try:
                sent = await self.hub.tg(SendWidget(
                    chat_id=self.host.id, html=pult.HTML, chat_data=pult.pack(self.pult_state) or None, allow_queries=True,
                    caption=f"{text}\nЕсли вместо пульта пусто, обнови Телеграм или нажми «Простой пульт».", reply_markup=kb))
                self.pult = sent.message_id
                return True
            except (TelegramBadRequest, TelegramNotFound) as e:
                log.warning("виджет не отправился, пульт будет обычным: %s", e)
                if "chat not found" in str(e):
                    return False
                self.hub.no_widgets = True
                text, kb = self.hub.panel(self)
            except TelegramForbiddenError:
                return False
        return await self.dm(self.host.id, text, kb) is not None

    async def close_pult(self) -> None:
        if self.pult and self.host:
            await self.hub.tg.soft(DeleteMessage(chat_id=self.host.id, message_id=self.pult))
        self.pult = None

    async def plain_pult(self) -> None:
        """Ведущий не видит виджет — те же кнопки обычным сообщением, прямо посреди вопроса."""
        self.settings["pult"] = "plain"
        await self.open_pult()
        if self.card_text:
            sent = await self.dm(self.host.id, self.card_text)
            self.card = sent.message_id if sent else None
        await self.update_card(*self.card_now)

    async def send_card(self, theme: Theme, q: Question) -> None:
        if not self.host:
            return
        lines = [f"🃏 <b>{esc(theme.name)}</b> · {num(self.price)}"]
        lines += [esc(cut(i.value.strip(), 600)) for i in q.content if i.type == "text"]
        lines.append(f"\nОтвет: <b>{esc(cut(self.host_answer(q), 800))}</b>")
        if q.wrong:
            lines.append(f"Неверно: {esc(cut(' / '.join(q.wrong), 400))}")
        if q.comments:
            lines.append(f"💬 {esc(cut(q.comments, 400))}")
        if q.info.showman:
            lines.append(f"🤫 {esc(cut(q.info.showman, 400))}")
        self.card_text = "\n".join(lines)
        self.pult_state = {
            "th": theme.name, "pr": num(self.price) if self.price else "", "a": self.host_answer(q),
            "q": " ".join([i.value.strip() for i in q.content if i.type == "text"]
                          + ([f"🤫 {q.info.showman}"] if q.info.showman else []))}
        if self.pult:
            await self.update_card("Смотрим вопрос")
            return
        old, self.card = self.card, None
        if old and self.settings["clean"]:
            self.spawn(self.hub.tg.soft(DeleteMessage(chat_id=self.host.id, message_id=old)))
        sent = await self.dm(self.host.id, self.card_text)
        self.card = sent.message_id if sent else None

    async def update_card(self, status: str, stage: Stage | None = None, kind: str = "",
                          seconds: float | None = None, fresh: bool = False) -> None:
        """Статус и кнопки у ведущего. kind: j — судить, go — дальше, f — больше не ждать."""
        self.card_now = (status, stage, kind, seconds)
        if not self.host:
            return
        if self.pult:
            if fresh:  # вопрос позади, ответ на пульте больше не нужен
                self.pult_state = {}
            for key in ("st", "s", "k", "t", "d"):
                self.pult_state.pop(key, None)
            self.pult_state["st"] = pult.plain(status)
            if stage and kind:
                self.pult_state |= {"s": stage.id, "k": kind}
            if seconds and not self.paused:
                self.pult_state |= {"t": round(time.time() + seconds, 1), "d": round(seconds, 1)}
            if self._pult_task is None or self._pult_task.done():
                self._pult_task = self.spawn(self._push_pult())
        elif self.card and not fresh:
            kb = {"j": lambda: self.judge_rows(stage, False),
                  "go": lambda: keyboard([stage.button("▶️ Дальше", "go", style="primary")]),
                  "f": lambda: keyboard([stage.button("⏩ Больше не ждать", "f")])}[kind]() if stage and kind else None
            timer = f" · {round(seconds)} с" if seconds else ""
            await self.edit(self.card, f"{self.card_text}\n\n{status}{timer}", kb, chat=self.host.id)

    async def _push_pult(self) -> None:
        """Отправляет на виджет последнее состояние; промежуточные, если не успели уйти, пропускает."""
        sent = None
        while self.pult and self.host and (data := pult.pack(self.pult_state)) != sent:
            await self.hub.tg.soft(EditMessageWidgetData(chat_id=self.host.id, message_id=self.pult, chat_data=data))
            sent = data

    # --- правильный ответ ------------------------------------------

    async def show_answer(self, q: Question, kb=None) -> float:
        note = f"\n💬 <i>{esc(cut(q.comments, 300))}</i>" if q.comments else ""
        header = f"💡 <b>Ответ:</b> {esc(cut(q.right_text() or '—', 500))}{note}"
        point, media = q.point(), self.pack.get(q.image()) if q.answer_type == "point" else None
        if media and point:
            path, key = self.pack.path(media), f"answer:{q.right[0]}:{q.deviation}:{media.path}"

            def fresh() -> BufferedInputFile:
                return BufferedInputFile(grid.draw_answer(path, point, q.deviation), "answer.jpg")
            await self._send_file(Media("", "photo"), key, fresh, header, None if q.answer else kb, None)
            if not q.answer:
                return 0
            header = ""
        _, playing, _ = await self.show(q.answer, header, kb=kb)
        return playing

    async def after_question(self, q: Question) -> None:
        """Ответ, пауза и дальше; при ручном темпе ждём кнопку ведущего."""
        if not (self.settings["managed"] and self.host):
            await self.sleep(await self.show_answer(q) + RIGHT_PAUSE)
            return
        with self.open_stage() as stage:
            def go(user: int, _: str):
                if not self.is_host(user):
                    return
                stage.finish()
            stage.actions = {"go": go}
            private = self.pult or self.card
            await self.show_answer(q, None if private else keyboard([stage.button("▶️ Дальше", "go", style="primary")]))
            await self.update_card("Ответ показан", stage, "go")
            await self.wait(stage, None)

    # --- особые вопросы ----------------------------------------------------------

    async def pick_player(self, text: str, options: list[Player]) -> Player:
        with self.open_stage() as stage:
            def pick(user: int, arg: str):
                if user != self.chooser and not self.is_host(user):
                    return
                stage.finish(int(arg))
            stage.actions = {"p": pick}
            message = await self.send(text, keyboard(*[[stage.button(cut(p.name, 40), "p", p.id)] for p in options]))
            result = await self.wait(stage, STAKE_TIME)
        await self.set_kb(message)
        return self.players.get(result) or random.choice([p for p in options if p.id in self.players] or options)

    async def pick_price(self, player: Player, prices: list[int]) -> int:
        if len(prices) == 1:
            return prices[0]
        with self.open_stage() as stage:
            def pick(user: int, arg: str):
                if user != player.id and not self.is_host(user):
                    return
                stage.finish(int(arg))
            stage.actions = {"p": pick}
            buttons = [stage.button(num(p), "p", p) for p in prices]
            message = await self.send(f"💰 {player.link}, выбери цену вопроса",
                                      keyboard(*[buttons[i:i + 4] for i in range(0, len(buttons), 4)]))
            result = await self.wait(stage, STAKE_TIME)
        await self.set_kb(message)
        return prices[0] if result is TIMEOUT else result

    async def play_secret(self, rnd: Round, theme: Theme, q: Question, kind: str) -> None:
        chooser = self.current_chooser()
        low, high, step = q.price_set or (q.price, q.price, 0)
        if not low and not high:  # «минимум или максимум раунда»
            every = [x.price for t in rnd.themes for x in t.questions if x.price > 0] or [q.price]
            low, high, step = min(every), max(every), 0
        prices = [low] if high <= low else [low, high] if step <= 0 else list(range(low, high + 1, step))
        if len(prices) > 24:
            prices = prices[::-(-len(prices) // 24)]
        others = [p for p in self.players.values() if p.id != chooser.id]
        options = list(self.players.values()) if q.selection_mode == "any" or not others else others
        text = f"🐱 <b>Кот в мешке!</b>\n{chooser.link}, кому отдашь вопрос?"
        if kind == "secretPublicPrice":
            cost = num(low) if len(prices) == 1 else f"от {num(prices[0])} до {num(prices[-1])}"
            text += f"\nТема: <b>{esc(q.theme or theme.name)}</b> · цена: {cost}"
        target = await self.pick_player(text, options)
        self.price = await self.pick_price(target, prices)
        self.chooser = target.id
        if kind == "secretNoQuestion":
            target.score += self.price
            await self.send(f"🎁 Вопроса нет — {esc(target.name)} просто получает <b>{signed(self.price)}</b>!")
            await self.sleep(RIGHT_PAUSE)
            return
        shown = Theme(q.theme or theme.name)
        await self.play_direct(shown, q, target, note=f"🐱 Кот в мешке, отвечает {target.link}")

    async def play_stake(self, theme: Theme, q: Question) -> None:
        """Аукцион: по кругу, пока не останется один. Ва-банк бьётся только большим ва-банком."""
        chooser = self.current_chooser()
        ids = list(self.players)
        start = ids.index(chooser.id)
        queue = deque(ids[start:] + ids[:start])
        leader, high, all_in = None, 0, False
        await self.send(f"💰 <b>Вопрос со ставкой!</b>\nТема: <b>{esc(theme.name)}</b>, номинал {num(q.price)}")
        while queue:
            player = self.players.get(queue.popleft())
            if player is None:
                continue
            if leader is player:
                break
            if leader is not None and player.score <= high:
                continue  # перебить нечем
            bid = await self.ask_bid(player, q.price if leader is None else high, leader is None, all_in)
            if bid is None:
                continue
            leader, high = player, bid
            all_in = bid == player.score and bid > q.price
            queue.append(player.id)
        if leader is None:
            leader, high = chooser, q.price
        self.price = high
        await self.play_direct(theme, q, leader, note=f"💰 Играет {leader.link}, ставка {num(high)}")

    async def ask_bid(self, player: Player, high: int, opening: bool, only_all_in: bool) -> int | None:
        step = 100 if high >= 100 else 10 if high >= 10 else 1
        bids: list[int] = [high] if opening else []
        if not only_all_in:
            bids += [b for k in (1, 2, 5, 10) if (b := high + step * k) < player.score]
        low = high if opening else high + 1

        with self.open_stage() as stage:
            def bid(user: int, arg: str):
                if user != player.id:
                    return
                stage.finish(None if arg == "pass" else int(arg))

            def text(user: int, value: str, private: bool):
                if user != player.id or private or not value.strip().isdigit():
                    return None
                amount = int(value)
                if amount == player.score and amount >= low or not only_all_in and low <= amount <= player.score:
                    stage.finish(amount)
                    return True
                return f"Можно от {num(low)} до {num(max(player.score, low))}"
            stage.actions, stage.on_text = {"b": bid}, text
            buttons = [stage.button(num(b), "b", b) for b in bids]
            rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
            if player.score > high:
                rows.append([stage.button(f"🔥 Ва-банк ({num(player.score)})", "b", player.score, "danger")])
            if not opening:
                rows.append([stage.button("Пас", "b", "pass")])
            message = await self.send(f"💰 {player.link}, твоя ставка?" +
                                      ("" if opening else f" Сейчас {num(high)}."), keyboard(*rows))
            result = await self.wait(stage, STAKE_TIME)
        if result is TIMEOUT:
            result = high if opening else None
        await self.edit(message, f"💰 {esc(player.name)}: " + ("пас" if result is None else f"<b>{num(result)}</b>"))
        return result

    # --- все отвечают письменно: финал, «для всех», квиз ---------------------------

    async def collect(self, title: str, people: list[Player], seconds: float, prompt: Callable, read: Callable,
                      actions: Callable[[Stage], dict] | None = None) -> dict[int, Any]:
        """Собирает от каждого ответ в личке. read(игрок, текст) → значение или строка-ошибка в Alert."""
        self.editing = None  # число в личке теперь ставка или ответ, а не забытая правка счёта
        got: dict[int, Any] = {}
        asked: list[Message] = []
        left = seconds
        with self.open_stage() as stage:
            def text_now() -> str:
                return f"{title}\n\n" + "\n".join(
                    f"{'✅' if p.id in got else '⏳'} {esc(p.name)}" for p in people) + \
                    f"\n\nПишите боту <b>в личку</b> — там секретно. ⏱ {math.ceil(left)} с"

            def rows() -> InlineKeyboardMarkup:
                return keyboard([Btn(text="✍️ Открыть личку с ботом", url=self.hub.link("p"))],
                                [stage.button("⏩ Больше не ждать (ведущий)", "f")] if self.host and not private else [])

            def tick(now: int) -> None:
                nonlocal left
                left = now
                self.spawn(self.edit(message, text_now(), rows()))

            def accept(user: int, value: str):
                player = next((p for p in people if p.id == user), None)
                if player is None:
                    return "Сейчас ты не отвечаешь"
                result = read(player, value)
                if isinstance(result, Alert):
                    return str(result)
                fresh = user not in got
                got[user] = result
                if fresh and len(got) < len(people):
                    self.spawn(self.edit(message, text_now(), rows()))
                if len(got) == len(people):
                    stage.finish()
                shown = num(result) if isinstance(result, int) else result
                return f"Принято: {shown}" + ("" if stage.future.done() else ". Пока идёт время, можно изменить.")

            def text(user: int, value: str, private: bool):
                return accept(user, value) if private and any(p.id == user for p in people) else None

            def vote(user: int, value: str):
                before = got.get(user)
                reply = accept(user, value)
                return None if before is not None and got[user] == before else reply  # повторное нажатие

            def force(user: int, _: str):
                if not self.is_host(user):
                    return
                stage.finish()

            async def ask(user: int):
                player = next((p for p in people if p.id == user), None)
                if player is None:
                    return False
                if sent := await prompt(stage, player):
                    asked.append(sent)
                return True

            private = bool(self.pult)
            if self.host and not self.pult:
                note = await self.dm(self.host.id, "Ждём, пока все напишут боту в личку.",
                                     keyboard([stage.button("⏩ Больше не ждать", "f")]))
                if note:
                    private = True
                    asked.append(note)
            message = await self.send(text_now(), rows())
            stage.actions, stage.on_text, stage.dm = {"v": vote, "f": force}, text, ask
            await asyncio.gather(*(ask(p.id) for p in people))
            if self.pult:
                await self.update_card("Все пишут боту в личку", stage, "f", seconds)
            if len(got) < len(people):
                await self.countdown(stage, seconds, tick, step=10)
            left = 0
            self.spawn(self.edit(message, text_now()))
            for sent in asked:
                self.drop(sent)
        return got

    async def collect_stakes(self, theme: Theme, people: list[Player]) -> dict[int, int]:
        # У кого 1 очко и меньше и нет несгораемой суммы, выбирать не из чего: ставка 1, как в SIGame.
        limits = {p.id: max(p.score, self.safe) for p in people}
        rich = [p for p in people if limits[p.id] > 1]
        stakes = {p.id: 1 for p in people}
        if not rich:
            return stakes

        async def prompt(stage: Stage, p: Player) -> Message | None:
            limit = limits[p.id]
            options = sorted({1, max(1, limit // 4), max(1, limit // 2), limit})
            safe = f"🛡 Можно ставить до {num(limit)}: ниже нуля не уйдёшь.\n" if limit > p.score else ""
            return await self.dm(p.id, f"💰 Тема: <b>{esc(theme.name)}</b>\nТвоя ставка? У тебя {num(p.score)}.\n{safe}"
                                       "Нажми кнопку или напиши число.",
                                 keyboard([stage.button(num(o), "v", o) for o in options]))

        def read(p: Player, value: str):
            value = value.replace(" ", "")
            if not value.isdigit() or not 1 <= int(value) <= limits[p.id]:
                return Alert(f"Ставка — число от 1 до {num(limits[p.id])}")
            return int(value)
        return stakes | await self.collect(
            f"💰 <b>Ставки!</b>\nТема: <b>{esc(theme.name)}</b>", rich, STAKE_TIME, prompt, read)

    async def collect_answers(self, theme: Theme, q: Question, people: list[Player], seconds: float) -> dict[int, str]:
        media, hint = None, "Напиши ответ сюда"
        if q.answer_type in ("point", "number"):
            media, parse, _, hint = self.exact(q)

            def read(p: Player, value: str):
                return parse(value) or Alert(hint)
        elif q.answer_type == "select":
            hint = "Выбери вариант"
            labels = {label.upper(): label for label, _ in q.options}

            def read(p: Player, value: str):
                return labels.get(value.strip().upper()) or Alert(hint)
        else:
            def read(p: Player, value: str):
                return cut(value.strip(), 300) or Alert(hint)

        async def prompt(stage: Stage, p: Player) -> Message | None:
            text = f"✍️ <b>{esc(theme.name)}</b>\nВопрос — в общем чате. {hint}."
            if media:
                with contextlib.suppress(TelegramForbiddenError, TelegramBadRequest):
                    return await self.send_grid(q, media, text, chat=p.id)
            elif q.answer_type == "select":
                return await self.dm(p.id, text, keyboard(*[
                    [stage.button(cut(f"{label}. {q.option_text(label)}", 60), "v", cut(label, 20))]
                    for label, _ in q.options]))
            else:
                return await self.dm(p.id, text)
        return await self.collect("✍️ <b>Отвечают все!</b>", people, seconds, prompt, read)

    async def play_for_all(self, theme: Theme, q: Question, people: list[Player], stakes: bool) -> None:
        people = [p for p in people if p.id in self.players]
        bets = await self.collect_stakes(theme, people) if stakes else {p.id: q.price for p in people}
        self.price = 0 if stakes else q.price
        _, playing, chars = await self.show_question(theme, q, "💰 Ставки сделаны" if stakes else "👥 Отвечают все")
        seconds = max(HIDDEN_TIME, q.duration or 0) + max(playing, min(20, chars / READING_SPEED))
        answers = await self.collect_answers(theme, q, people, seconds)
        for p in sorted(people, key=lambda p: p.score):
            if p.id not in self.players:
                continue
            answer = answers.get(p.id, "")
            self.price = bets[p.id]
            factor, message = await self.judge_written(q, p, answer)
            extra = f"\nСтавка: {num(bets[p.id])}" if stakes else ""
            await self.verdict(message, self.score(p, factor, answer) + extra)
            await self.sleep(1.5)
        await self.after_question(q)

    async def judge_written(self, q: Question, player: Player, answer: str) -> tuple[float, Message | None]:
        if not answer:
            return -1.0, None
        if q.answer_type == "select":
            return (1.0 if answer in q.right else -1.0), None
        if q.answer_type in ("point", "number"):
            return (1.0 if self.exact(q)[2](answer) else -1.0), None
        if self.auto:
            return (1.0 if rules.looks_right(answer, q.right) else -1.0), None
        with self.open_stage() as stage:
            stage.actions = self.judge_actions(stage, q)
            shown = f"💬 {esc(player.name)}: «{esc(answer)}»"
            message = await self.send(f"{shown}\n\n🎤 Решает ведущий…", self.group_rows(stage))
            await self.update_card(shown, stage, "j")
            result = await self.host_decision(stage)
        await self.update_card(f"{shown} {'✅' if result[1] > 0 else '❌' if result[1] < 0 else '🤷'}")
        return result[1], message

    async def final_round(self, rnd: Round) -> None:
        number = self.round_index
        everyone = self.settings["final_everyone"]
        people = [p for p in self.players.values() if everyone or p.score > 0]
        await self.send(f"🏁 <b>Финал: {esc(rnd.name)}</b>\n\n{self.scores()}",
                        rich=looks.scores(self, f"🏁 Финал: {esc(rnd.name)}"),
                        screen=self.score_screen("🏁 ФИНАЛ"), caption=f"🏁 <b>Финал: {esc(rnd.name)}</b>")
        if not people:
            await self.send("В финал никто не прошёл: нужен счёт больше нуля.")
            return
        await self.sleep(3)
        left = [t for t in range(len(rnd.themes)) if (number, t, 0) not in self.played]
        if not self.settings["final_all"] and len(left) > 1:
            left = [await self.remove_themes(rnd, left, sorted(people, key=lambda p: p.score))]
        for t in left:
            theme = rnd.themes[t]
            await self.send(f"🎯 Играем тему <b>{esc(theme.name)}</b>")
            self.played.add((number, t, 0))
            await self.guarded(rnd, theme, theme.questions[0], hidden=people)
            self.hub.save(self)

    async def remove_themes(self, rnd: Round, left: list[int], order: list[Player]) -> int:
        """Игроки по очереди вычёркивают темы, начиная с отстающего."""
        left, message, last = list(left), None, ""
        turn = itertools.cycle(order)
        while len(left) > 1:
            player = next(turn)
            if player.id not in self.players:
                if not any(p.id in self.players for p in order):
                    raise StopGame
                continue
            with self.open_stage() as stage:
                def pick(user: int, arg: str):
                    if user != player.id and not self.is_host(user):
                        return
                    if int(arg) in left:
                        stage.finish(int(arg))
                stage.actions = {"x": pick}
                old, message = message, await self.send(
                    f"{last}🗑 {player.link}, убери одну тему",
                    keyboard(*[[stage.button(cut(rnd.themes[t].name, 60), "x", t)] for t in left]))
                await self.delete(old)
                result = await self.wait(stage, CHOOSE_TIME)
            if result is TIMEOUT:
                result = random.choice(left)
            left.remove(result)
            last = f"❌ {esc(player.name)} убирает «{esc(rnd.themes[result].name)}»\n\n"
        await self.delete(message)
        return left[0]


def _chunks(text: str) -> list[str]:
    """Режет длинный текст по строкам под лимит сообщения."""
    out = []
    while len(text) > TEXT:
        at = text.rfind("\n", 0, TEXT)
        at = at if at > 0 else text.rfind(" ", 0, TEXT)
        at = at if at > 0 else TEXT
        out.append(text[:at])
        text = text[at:].lstrip()
    return out + [text or "…"]
