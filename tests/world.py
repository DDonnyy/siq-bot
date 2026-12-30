"""Имитация Телеграма: принимает вызовы Bot API, следит за лимитами и доставляет их «людям»."""
from __future__ import annotations

import asyncio
import datetime as dt
import itertools
import json
import random
import re
import shutil
import zlib
from html.parser import HTMLParser

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import (Animation, Audio, CallbackQuery, Chat, Document, ForceReply, FSInputFile, InlineKeyboardMarkup, InputFile,
                           Message, PhotoSize, ReplyKeyboardMarkup, Update, User, Video, Voice, ChatMemberMember, ChatMemberOwner,
                           Widget, WidgetQuery, WidgetQueryTypeData)

from sibot.download import attachment

GROUP = -1001
NOW = dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc)
BOT = User(id=1, is_bot=True, first_name="Bot", username="test_bot")


class Tags(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.text = [], ""

    def handle_starttag(self, tag, attrs):
        assert tag in ("b", "i", "a", "code"), tag
        self.stack.append(tag)

    def handle_endtag(self, tag):
        assert self.stack and self.stack.pop() == tag, "теги не сходятся"

    def handle_data(self, data):
        self.text += data


class RichTags(HTMLParser):
    """Проверяет Rich HTML по списку тегов из документации Bot API."""
    ALLOWED = {"b", "i", "a", "code", "h2", "h3", "p", "ul", "li", "blockquote", "aside", "footer", "table", "tr", "th", "td"}
    INLINE = {"b", "i", "a", "code", "br"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.text = [], ""

    def handle_starttag(self, tag, attrs):
        if tag == "br":
            self.text += "\n"
            return
        assert tag in self.ALLOWED, tag
        parent = self.stack[-1] if self.stack else None
        if tag not in self.INLINE:  # блоки не вкладываются друг в друга, кроме списков и таблиц
            assert (parent, tag) in {(None, tag), ("ul", "li"), ("table", "tr"), ("tr", "th"), ("tr", "td")}, (parent, tag)
            assert tag not in ("li", "tr", "th", "td") or parent, tag
        else:
            assert parent, "текст вне блока"
        self.stack.append(tag)

    def handle_endtag(self, tag):
        assert self.stack and self.stack.pop() == tag, "теги не сходятся"
        self.text += "\n" if tag not in self.INLINE else ""

    def handle_data(self, data):
        assert self.stack or not data.strip(), "текст вне блока"
        self.text += data


def plain_rich(html: str) -> str:
    parser = RichTags()
    parser.feed(html)
    parser.close()
    assert not parser.stack and parser.text.strip()
    return parser.text


def plain(text: str) -> str:
    parser = Tags()
    parser.feed(text)
    parser.close()
    assert not parser.stack, f"не закрыт тег: {text[:200]}"
    return parser.text


class World(BaseSession):
    def __init__(self, flaky: float = 0.0):
        self.menus: dict[int, list[str]] = {}  # постоянные кнопки в личке
        super().__init__()
        self.ids = itertools.count(1)
        self.messages: dict[tuple[int, int], Message] = {}
        self.forced: set[tuple[int, int]] = set()
        self.raw: dict[tuple[int, int], str] = {}
        self.events: asyncio.Queue = asyncio.Queue()
        self.opened: set[int] = set()  # кто нажал «Старт» в личке
        self.log: list[tuple[int, str]] = []
        self.popups: list[tuple[int, str]] = []
        self.calls: dict[str, int] = {}
        self.uploads = 0
        self.no_rich = False  # сервер, который не принимает карточки
        self.no_photo = False  # в чате запрещены картинки
        self.no_widgets = False  # сервер, который не знает sendWidget
        self.answered: list[str] = []  # запросы виджетов, на которые бот ответил
        self.names: list[str] = []
        self.flaky = flaky
        self.bot = Bot("1:TEST", session=self, default=DefaultBotProperties(parse_mode="HTML"))
        self.dispatcher: Dispatcher | None = None
        self.updates = itertools.count(1)
        self.files: dict = {}

    async def close(self): ...
    async def stream_content(self, *a, **k):
        yield b""

    # --- вызовы бота ---------------------------------------------------------

    def _markup(self, markup) -> None:
        if not isinstance(markup, InlineKeyboardMarkup):
            return
        buttons = [b for row in markup.inline_keyboard for b in row]
        assert 0 < len(buttons) <= 100
        for row in markup.inline_keyboard:
            assert 0 < len(row) <= 8
        for b in buttons:
            assert b.text.strip()
            assert b.url or 1 <= len(b.callback_data.encode()) <= 64

    def _body(self, text: str | None, limit: int) -> str:
        text = plain(text or "")
        assert len(text.encode("utf-16-le")) // 2 <= limit, "слишком длинный текст"
        return text

    def _file(self, method, value) -> str:
        if isinstance(value, InputFile):
            self.uploads += 1
            self.names.append(value.filename)
            if isinstance(value, FSInputFile):
                assert value.path.stat().st_size < 50 * 1024 * 1024
            else:
                assert value.data
            return f"id{next(self.ids)}"
        assert value.startswith("id")
        return value

    async def make_request(self, bot, method, timeout=None):
        name = type(method).__name__
        self.calls[name] = self.calls.get(name, 0) + 1
        if self.flaky and random.random() < self.flaky:
            raise TelegramRetryAfter(method=method, message="flood", retry_after=0)
        chat = getattr(method, "chat_id", None)
        markup = getattr(method, "reply_markup", None)
        self._markup(markup)
        rich = getattr(method, "rich_message", None)
        if rich and self.no_rich:
            raise TelegramBadRequest(method=method, message="rich messages are not supported")
        if name == "SendPhoto" and self.no_photo:
            raise TelegramBadRequest(method=method, message="not enough rights to send photos to the chat")
        if name.startswith("Send"):
            if chat > 0 and chat not in self.opened:
                raise TelegramForbiddenError(method=method, message="bot can't initiate conversation")
            extra = {}
            if rich:
                extra["text"], raw = plain_rich(rich.html), rich.html
            elif name == "SendMessage":
                extra["text"] = self._body(method.text, 4096)
                assert extra["text"].strip()
                raw = method.text
            elif name == "SendWidget":
                if chat < 0 or self.no_widgets:
                    raise TelegramBadRequest(method=method, message="widgets can't be sent to this chat")
                code = method.html.encode()
                assert len(code) <= 32768 and len(zlib.compress(code, 9)) <= 4096 and method.allow_queries
                assert len((method.chat_data or "").encode()) <= 1024
                raw = method.caption
                extra["caption"] = self._body(raw, 1024)
                extra["widget"] = Widget(html=method.html, chat_data=method.chat_data)
            else:
                extra["caption"] = self._body(method.caption, 1024) or None
                raw = method.caption or ""
                kind = name[4:].lower()
                fid = self._file(method, getattr(method, kind))
                common = dict(file_id=fid, file_unique_id=fid)
                extra[kind] = {
                    "photo": lambda: [PhotoSize(width=1, height=1, **common)],
                    "video": lambda: Video(width=1, height=1, duration=1, **common),
                    "animation": lambda: Animation(width=1, height=1, duration=1, **common),
                    "audio": lambda: Audio(duration=1, **common),
                    "voice": lambda: Voice(duration=1, **common),
                    "document": lambda: Document(**common)}[kind]()
            message = self._message(chat, BOT, markup if isinstance(markup, InlineKeyboardMarkup) else None, **extra)
            if isinstance(markup, ReplyKeyboardMarkup):
                assert chat > 0 and markup.is_persistent
                self.menus[chat] = [b.text for row in markup.keyboard for b in row]
            if isinstance(markup, ForceReply):
                self.forced.add((chat, message.message_id))
            self._show(message, raw, isinstance(markup, ForceReply))
            return message
        if name in ("EditMessageText", "EditMessageReplyMarkup"):
            old = self.messages.get((chat, method.message_id))
            if old is None or (chat, method.message_id) in self.forced:
                raise TelegramBadRequest(method=method, message="message can't be edited")
            update = {"reply_markup": markup}
            if name == "EditMessageText":
                if old.text is None:
                    raise TelegramBadRequest(method=method, message="there is no text in the message to edit")
                update["text"] = plain_rich(rich.html) if rich else self._body(method.text, 4096)
            if old.reply_markup == markup and update.get("text", old.text) == old.text:
                raise TelegramBadRequest(method=method, message="message is not modified")
            message = old.model_copy(update=update)
            self.messages[chat, method.message_id] = message
            self._show(message, rich.html if rich else getattr(method, "text", self.raw.get((chat, method.message_id), "")), False)
            return message.as_(bot)
        if name == "EditMessageWidgetData":
            old = self.messages.get((chat, method.message_id))
            if old is None or old.widget is None:
                raise TelegramBadRequest(method=method, message="message can't be edited")
            if old.widget.chat_data == method.chat_data:
                raise TelegramBadRequest(method=method, message="message is not modified")
            assert len(method.chat_data.encode()) <= 1024
            message = old.model_copy(update={"widget": Widget(html=old.widget.html, chat_data=method.chat_data)})
            self.messages[chat, method.message_id] = message
            self.log.append((chat, method.chat_data))
            self.events.put_nowait((message, None, False))
            return True
        if name == "AnswerWidgetQuery":
            self.answered.append(method.widget_query_id)
            return True
        if name == "DeleteMessages":
            assert 1 <= len(method.message_ids) <= 100
            for mid in method.message_ids:
                self.messages.pop((chat, mid), None)
            return True
        if name == "DeleteMessage":
            return self.messages.pop((chat, method.message_id), None) is not None
        if name == "AnswerCallbackQuery":
            if method.text:
                assert len(method.text) <= 200
                self.popups.append((int(method.callback_query_id.split("-")[0]), method.text))
            return True
        if name == "GetChatMember":
            user = User(id=method.user_id, is_bot=False, first_name="x")
            return ChatMemberMember(user=user)
        raise NotImplementedError(name)

    def _message(self, chat: int, user: User, markup=None, **extra) -> Message:
        message = Message(message_id=next(self.ids), date=NOW, from_user=user, reply_markup=markup,
                          chat=Chat(id=chat, type="private" if chat > 0 else "supergroup", title="g"), **extra)
        self.messages[chat, message.message_id] = message
        return message.as_(self.bot)

    def _show(self, message: Message, raw: str, forced: bool) -> None:
        self.raw[message.chat.id, message.message_id] = raw
        self.log.append((message.chat.id, message.text or message.caption or ""))
        mention = re.search(r"tg://user\?id=(\d+)", raw)
        self.events.put_nowait((message, int(mention[1]) if mention else None, forced))

    # --- действия людей ---------------------------------------------------------

    async def _feed(self, **update) -> None:
        await self.dispatcher.feed_update(self.bot, Update(update_id=next(self.updates), **update))

    async def click(self, user: User, message: Message, data: str) -> None:
        await self._feed(callback_query=CallbackQuery(
            id=f"{user.id}-{next(self.ids)}", from_user=user, chat_instance="1", data=data, message=message))

    async def tap(self, user: User, message: Message, value: str) -> None:
        """Кнопка на виджете: value — как в pult.html, например «j:1»."""
        data = f"s:{widget(message).get('s', 'none')}:{value}"
        assert len(data.encode()) <= 64
        await self._feed(widget_query=WidgetQuery(
            id=f"{user.id}-{next(self.ids)}", from_user=user, chat_instance="1", data=data, chat=message.chat,
            message_id=message.message_id, type=WidgetQueryTypeData()))

    async def write(self, user: User, text: str, chat: int | None = None) -> None:
        if chat is None:
            self.opened.add(user.id)
        await self._feed(message=self._message(chat or user.id, user, text=text))


    # --- личка с редактором -----------------------------------------------------

    async def send(self, user: User, path, kind: str = "document", caption: str | None = None) -> None:
        """Человек присылает файл; FakeDownloader отдаст его боту."""
        fid = f"id{next(self.ids)}"
        self.files[fid] = path
        common = dict(file_id=fid, file_unique_id=fid, file_size=path.stat().st_size)
        body = {"photo": lambda: [PhotoSize(width=1, height=1, **common)],
                "audio": lambda: Audio(duration=1, **common), "voice": lambda: Voice(duration=1, **common),
                "video": lambda: Video(width=1, height=1, duration=1, **common),
                "document": lambda: Document(file_name=path.name, **common)}[kind]()
        await self._feed(message=self._message(user.id, user, caption=caption, **{kind: body}))

    def screen(self, user: User) -> Message:
        """Последнее сообщение бота с кнопками в личке."""
        return next(m for (chat, _), m in sorted(self.messages.items(), key=lambda x: -x[0][1])
                    if chat == user.id and m.from_user.id == BOT.id and m.reply_markup)

    async def press(self, user: User, text: str) -> str:
        """Жмёт кнопку, в названии которой есть text, и возвращает новый экран."""
        screen = self.screen(user)
        hit = [b for b in buttons(screen) if text in b.text]
        assert hit, f"нет кнопки «{text}»: {[b.text for b in buttons(screen)]}\n{screen.text}"
        await self.click(user, screen, hit[0].callback_data)
        return self.screen(user).text


class FakeDownloader:
    def __init__(self, world: World):
        self.world = world

    async def fetch(self, message: Message, target) -> None:
        shutil.copyfile(self.world.files[attachment(message)[0].file_id], target)


def widget(message: Message) -> dict:
    """Что сейчас показывает виджет."""
    return json.loads(message.widget and message.widget.chat_data or "{}")


def buttons(message: Message) -> list:
    return [b for row in (message.reply_markup.inline_keyboard if message.reply_markup else []) for b in row]


def find(message: Message, action: str) -> list[str]:
    """callback_data всех кнопок с этим действием."""
    return [b.callback_data for b in buttons(message) if b.callback_data and b.callback_data.split(":")[2] == action]
