"""Редактор паков в личке: экраны, кнопки и ввод. Логика пака взята из SIQuester (MIT, © VladimirKhil)."""
from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import re
import secrets
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from html import escape
from pathlib import Path

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.methods import (DeleteMessage, EditMessageText, SendAnimation, SendAudio, SendDocument, SendMessage,
                             SendPhoto, SendVideo)
from aiogram.types import (BufferedInputFile, CallbackQuery, FSInputFile, InlineKeyboardButton as Btn, Message)

from . import grid, plaintext
from .download import Downloader, attachment
from .drafts import MB, TAGS, TEMPLATES, Draft, Drafts, append_item, cell_center, make_rounds, next_price, set_point
from .game import Alert, cut, esc, keyboard, num, size
from .library import _image
from .pack import Info, Item, PackError, Question, Round, Theme

log = logging.getLogger(__name__)
PAGE = 20
LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
KINDS = {"image": "🖼 картинка", "audio": "🎵 звук", "video": "🎬 видео", "html": "🌐 страница"}
TYPES = {"": "Обычный", "stake": "Аукцион (ставка)", "secret": "Кот в мешке", "secretPublicPrice": "Кот: цена и тема видны",
         "secretNoQuestion": "Кот без вопроса (просто очки)", "noRisk": "Без риска (×2)", "forAll": "Для всех",
         "stakeAll": "Для всех со ставкой"}
ANSWERS = {"text": "Текст", "select": "Варианты на выбор", "number": "Число", "point": "Точка на картинке"}
RADII = {"0.03": "маленькая", "0.08": "средняя", "0.15": "большая"}
AGES = ["", "0+", "6+", "12+", "16+", "18+"]
SPAN = re.compile(r"\s*(\d+:)?(\d+(?:[.,]\d+)?)\s*[-–—]\s*(\d+:)?(\d+(?:[.,]\d+)?)\s*")
CONTENT_HINT = "Текст, картинка, музыка, голосовое, видео или гифка. Можно несколько сообщений подряд."
WELCOME = ("🛠 <b>Редактор паков</b>\n\nСоберу настоящий .siq: его откроют и SIGame, и SIQuester, и я сам. "
           "Всё сохраняется сразу.")

# что спросить: вид ввода → текст
ASKS = {
    "name": "✏️ Пришли новое название.",
    "comment": "💬 Пришли комментарий. У вопроса я покажу его после ответа, у раунда и темы — в начале.",
    "showman": "🤫 Пришли подсказку, которую увидит только ведущий.",
    "sources": "📚 Пришли источники, каждый с новой строки.",
    "authors": "👤 Пришли авторов, каждого с новой строки.",
    "tags": "🏷 Пришли темы пака через запятую.",
    "logo": "🖼 Пришли картинку-обложку.",
    "price": "💰 Пришли цену вопроса.",
    "prices": "💰 Пришли первую цену и шаг через пробел, например <code>100 100</code>.\nПересчитаю все вопросы здесь.",
    "wrong": "❌ Пришли ответы, которые точно не засчитывать, — каждый с новой строки.",
    "time": "⏱ Сколько секунд давать на ответ? Пришли число, <code>0</code> — как в настройках игры.",
    "secret_theme": "🐱 Пришли тему, которую объявить для кота в мешке.",
    "secret_price": "🐱 Пришли цену: <code>500</code>, выбор <code>200-1000</code>, выбор с шагом "
                    "<code>200-1000/200</code> или <code>0</code> — минимум или максимум раунда.",
    "deviation": "↔️ На сколько можно ошибиться? Пришли число, <code>0</code> — только точный ответ.",
    "trim": "✂️ Какой кусок оставить? Например, <code>0:15-0:40</code>.",
    "seconds": "⏱ Сколько секунд показывать? <code>0</code> — сам решу.",
    "edit_text": "✏️ Пришли новый текст.",
    "option": "🔤 Пришли варианты, каждый с новой строки. Перед правильным поставь <code>+</code>:\n\n"
              "<code>Лев\n+ Тигр\nСлон</code>\n\nВариант-картинку можно добавить потом.",
    "find": "🔎 Что найти? Ищу в названиях тем, вопросах и ответах.",
    "siq": "📂 Пришли файл .siq.",
    "text": "📄 Пришли вопросы текстом или файлом .txt. Можно несколькими сообщениями. Вот формат:\n\n"
            f"<code>{escape(plaintext.EXAMPLE)}</code>\n\nНесколько верных ответов раздели « / ».",
}
CLEARABLE = {"comment", "showman", "sources", "authors", "tags", "wrong", "logo"}


@dataclass
class Ask:
    kind: str
    path: tuple[int, ...] = ()
    arg: str = ""
    buffer: str = ""


@dataclass
class Session:
    user: int
    name: str
    draft: Draft | None = None
    view: str = "home"
    path: tuple[int, ...] = ()
    arg: str = ""
    page: int = 0
    message: int | None = None
    ask: Ask | None = None
    filling: tuple[int, ...] | None = None  # «заполнить подряд»: где мы сейчас
    note: str = ""
    found: list[tuple[str, str]] = field(default_factory=list)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def parse_path(text: str) -> tuple[int, ...]:
    return tuple(int(x) for x in text.split(".")) if text else ()


def dotted(path: tuple[int, ...]) -> str:
    return ".".join(map(str, path))


def number(text: str, low: int = 0, high: int = 1_000_000) -> int:
    digits = re.sub(r"\s", "", text)
    if not re.fullmatch(r"\d{1,9}", digits) or not low <= int(digits) <= high:
        raise PackError(f"Нужно целое число от {low} до {num(high)}.")
    return int(digits)


def lines(text: str) -> list[str]:
    return [x.strip() for x in text.splitlines() if x.strip()]


def brief(items: list[Item], limit: int = 40) -> str:
    text = " ".join(" ".join(i.value.split()) if i.type == "text" else KINDS[i.type][0] for i in items)
    return cut(text, limit)


class Editor:
    def __init__(self, hub, drafts: Drafts, downloader: Downloader, data: Path):
        self.hub, self.drafts, self.downloader, self.data = hub, drafts, downloader, data
        self.sessions: dict[int, Session] = {}
        self.offers: dict[int, set[str]] = {}  # какие паки библиотеки человек прислал сам
        self.heavy = asyncio.Semaphore(2)  # сколько файлов жмём одновременно

    def session(self, user) -> Session:
        return self.sessions.setdefault(user.id, Session(user.id, cut(user.full_name.strip() or "Автор", 60)))

    def offer(self, user: int, pack_id: str) -> Btn:
        """Кнопка «открыть в редакторе» — только для того, кто прислал пак."""
        self.offers.setdefault(user, set()).add(pack_id)
        return Btn(text="✏️ Открыть в редакторе", callback_data=f"e:-:openlib:0,,{pack_id}")

    # --- поиск места в паке -------------------------------------------------------

    @staticmethod
    def node(draft: Draft, path: tuple[int, ...]):
        obj = draft.pack
        for key, i in zip(("rounds", "themes", "questions"), path):
            obj = getattr(obj, key)[i]
        return obj

    @staticmethod
    def siblings(draft: Draft, path: tuple[int, ...]) -> list:
        return getattr(Editor.node(draft, path[:-1]), ("rounds", "themes", "questions")[len(path) - 1])

    def clamp(self, s: Session) -> None:
        """После удаления или отмены места может уже не быть — поднимаемся выше."""
        while s.path:
            try:
                self.node(s.draft, s.path)
                break
            except IndexError:
                s.path, s.view, s.arg = s.path[:-1], "node", ""
        if len(s.path) == 3 and s.view in ("content", "item"):
            items = self.items(s.draft, s.path, s.arg)
            if items is None:
                s.view, s.arg = "node", ""
            elif s.view == "item" and int(s.arg.split("~")[1]) >= len(items):
                s.view, s.arg = "content", s.arg.split("~")[0]

    def items(self, draft: Draft, path: tuple[int, ...], part: str) -> list[Item] | None:
        """part: q — вопрос, a — показать после ответа, o2 — вариант ответа №2."""
        q, part = self.node(draft, path), part.split("~")[0]
        if part.startswith("o"):
            index = int(part[1:])
            return q.options[index][1] if index < len(q.options) else None
        return q.answer if part == "a" else q.content

    def where(self, draft: Draft, path: tuple[int, ...]) -> str:
        names = []
        for n in range(1, len(path) + 1):
            obj = self.node(draft, path[:n])
            names.append(num(obj.price) if n == 3 else cut(obj.name, 40) or ("Раунд" if n == 1 else "Тема") + f" {path[n - 1] + 1}")
        return " › ".join(names)

    # --- кнопки и отрисовка ---------------------------------------------------------

    @staticmethod
    def b(s: Session, text: str, action: str, path: tuple[int, ...] | None = None, arg: object = "",
          style: str | None = None) -> Btn:
        ident, rev = (s.draft.id, s.draft.rev) if s.draft else ("-", 0)
        path = s.path if path is None else path
        return Btn(text=text, callback_data=f"e:{ident}:{action}:{rev},{dotted(path)},{arg}", style=style)

    def pager(self, s: Session, total: int, per: int = PAGE) -> list[Btn]:
        s.page = max(0, min(s.page, (total - 1) // per))
        row = [self.b(s, "‹", "page", arg=s.page - 1)] if s.page else []
        return row + ([self.b(s, "›", "page", arg=s.page + 1)] if (s.page + 1) * per < total else [])

    async def render(self, s: Session, fresh: bool = False) -> None:
        if s.draft:
            self.clamp(s)
        text, kb = self.ask_view(s) if s.ask else getattr(self, f"view_{s.view}")(s)
        if s.note:
            text, s.note = f"{s.note}\n\n{text}", ""
        if s.message and not fresh:
            try:
                await self.hub.tg(EditMessageText(chat_id=s.user, message_id=s.message, text=text, reply_markup=kb))
                return
            except TelegramBadRequest as e:
                if "not modified" in str(e):
                    return
        old, s.message = s.message, None
        s.message = (await self.hub.tg(SendMessage(chat_id=s.user, text=text, reply_markup=kb))).message_id
        if old:
            await self.hub.tg.soft(DeleteMessage(chat_id=s.user, message_id=old))

    def go(self, s: Session, view: str = "node", path: tuple[int, ...] | None = None, arg: str = "") -> None:
        s.view, s.arg, s.page, s.ask, s.filling = view, arg, 0, None, None
        s.path = s.path if path is None else path

    async def drop_screen(self, s: Session) -> None:
        """Экран всегда последний в чате: перед тем как прислать что-то ещё, старый убираем."""
        old, s.message = s.message, None
        if old:
            await self.hub.tg.soft(DeleteMessage(chat_id=s.user, message_id=old))

    # --- экраны ---------------------------------------------------------------------

    def ask_view(self, s: Session):
        b, ask, rows = self.b, s.ask, []
        if ask.kind == "new":
            return "✏️ Как назовём пак?", keyboard([b(s, "✖️ Отмена", "cancel")])
        if s.filling is not None:
            return self.fill_view(s)
        text = ASKS.get(ask.kind) or self.answer_hint(self.node(s.draft, ask.path))
        if s.draft and ask.path:
            text = f"<i>{esc(self.where(s.draft, ask.path))}</i>\n\n{text}"
        if ask.kind == "text" and ask.buffer:
            try:
                rounds = plaintext.parse(ask.buffer, len(s.draft.pack.rounds) + 1)
                count = [q for r in rounds for t in r.themes for q in t.questions]
                empty = sum(not q.filled for q in count)
                text = (f"📄 Разобрал: раундов {len(rounds)}, тем {sum(len(r.themes) for r in rounds)}, "
                        f"вопросов {len(count)}." + (f"\n⚠️ Без ответа или без текста: {empty}." if empty else "")
                        + "\n\nПришли продолжение или добавляй.")
                rows.append([b(s, "✅ Добавить в пак", "addtext", ask.path, style="success")])
            except PackError as e:
                text = f"⚠️ {esc(e)}\n\nПришли продолжение или начни заново."
        if ask.kind in CLEARABLE:
            rows.append([b(s, "🧹 Очистить", "clear", ask.path)])
        return text, keyboard(*rows, [b(s, "✖️ Отмена", "cancel")])

    def view_home(self, s: Session):
        s.draft, s.path = None, ()
        mine = self.drafts.of(s.user)
        nav = self.pager(s, len(mine), 10)
        rows = []
        for d in mine[s.page * 10:(s.page + 1) * 10]:
            done = sum(q.filled for r in d.pack.rounds for t in r.themes for q in t.questions)
            rows.append([Btn(text=f"📦 {cut(d.pack.name, 40)} · {done}/{d.pack.question_count}",
                             callback_data=f"e:{d.id}:open:0,,")])
        text = WELCOME + ("\n\nТвои черновики:" if mine else "")
        return text, keyboard([self.b(s, "➕ Новый пак", "view", arg="new", style="primary")],
                              [self.b(s, "📂 Открыть .siq", "ask", arg="siq")], *rows, nav)

    def view_new(self, s: Session):
        b = self.b
        return ("➕ <b>Новый пак</b>\n\nС какой заготовки начнём? Всё можно поменять потом.", keyboard(
            [b(s, "🏆 Классика: 3 раунда × 6 тем × 5 + финал", "create", arg="classic")],
            [b(s, "⚡ Короткий: 2 раунда × 4 темы × 5 + финал", "create", arg="short")],
            [b(s, "🐣 Мини: 1 раунд × 3 темы × 5", "create", arg="mini")],
            [b(s, "📄 Из текста", "create", arg="text"), b(s, "⬜ Пустой", "create", arg="empty")],
            [b(s, "← Назад", "view", arg="home")]))

    def view_node(self, s: Session):
        return (self.pack_view, self.round_view, self.theme_view, self.question_view)[len(s.path)](s)

    def undo_row(self, s: Session) -> list[Btn]:
        return [self.b(s, "↩️ Отменить", "undo")] if s.draft.undo_stack else []

    @staticmethod
    def info_text(info: Info) -> str:
        out = [f"💬 {esc(cut(info.comments, 300))}"] if info.comments else []
        out += [f"🤫 {esc(cut(info.showman, 300))}"] if info.showman else []
        out += [f"📚 {esc(cut('; '.join(info.sources), 300))}"] if info.sources else []
        return "\n".join(out)

    def pack_view(self, s: Session):
        b, d = self.b, s.draft
        pack = d.pack
        questions = [q for r in pack.rounds for t in r.themes for q in t.questions]
        done, bad = sum(q.filled for q in questions), len(d.problems())
        text = (f"📦 <b>{esc(cut(pack.name, 200))}</b>\n👤 {esc(cut(', '.join(pack.authors), 200)) or 'автор не указан'}\n\n"
                f"Готово вопросов: {done} из {len(questions)}\nМедиа: {d.media_size_used() / MB:.1f} МБ")
        nav = self.pager(s, len(pack.rounds))
        rows = []
        for i, rnd in list(enumerate(pack.rounds))[s.page * PAGE:(s.page + 1) * PAGE]:
            qs = [q for t in rnd.themes for q in t.questions]
            rows.append([b(s, f"{'🏁' if rnd.final else '▫️'} {cut(rnd.name, 36) or f'Раунд {i + 1}'} · "
                              f"{sum(q.filled for q in qs)}/{len(qs)}", "go", (i,))])
        fill = [b(s, "⚡ Заполнять подряд", "fill", style="primary")] if self.targets(d) else []
        return text, keyboard(
            fill, *rows, nav, [b(s, "➕ Раунд", "add"), b(s, "➕ Финал", "add", arg="final")],
            [b(s, "📄 Добавить текстом", "ask", arg="text"), b(s, "📂 Добавить .siq", "ask", arg="siq")],
            [b(s, "📝 О паке", "view", arg="about"), b(s, "🔎 Найти", "ask", arg="find")],
            [b(s, f"🔍 Проверка: {bad}" if bad else "✅ Ошибок нет", "check")],
            [b(s, "💾 Скачать .siq", "export", style="success"), b(s, "🎲 Для игры", "publish", style="success")],
            [b(s, "📃 Вопросы текстом", "dump")]
            + ([b(s, "🗑 Удалить пак", "view", arg="delete")] if self.hub.access.delete_drafts(s.user) else []),
            self.undo_row(s) + [b(s, "← Мои паки", "view", arg="home")])

    def view_delete(self, s: Session):
        return (f"Удалить черновик «{esc(cut(s.draft.pack.name, 200))}» вместе с медиа? Вернуть его будет нельзя.", keyboard(
            [self.b(s, "🗑 Да, удалить", "drop", style="danger"), self.b(s, "Оставить", "go", ())]))

    def view_about(self, s: Session):
        b, p = self.b, s.draft.pack
        text = "\n".join(filter(None, [
            f"📝 <b>{esc(cut(p.name, 200))}</b>\n", f"👤 {esc(cut(', '.join(p.authors), 300)) or 'автор не указан'}",
            f"🎚 Сложность: {p.difficulty or 'не указана'}", f"🔞 Возраст: {esc(p.restriction) or 'не указан'}",
            f"🏷 {esc(cut(', '.join(p.tags), 300)) or 'темы не указаны'}", "🖼 Обложка есть" if p.logo else "",
            self.info_text(p.info)]))
        return text, keyboard(
            [b(s, "✏️ Название", "ask", arg="name"), b(s, "👤 Авторы", "ask", arg="authors")],
            [b(s, "🎚 Сложность", "view", arg="difficulty"), b(s, "🔞 Возраст", "age")],
            [b(s, "🏷 Темы пака", "view", arg="tags"), b(s, "🖼 Обложка", "ask", arg="logo")],
            [b(s, "💬 Комментарий", "ask", arg="comment"), b(s, "📚 Источники", "ask", arg="sources")],
            [b(s, "← К паку", "go", ())])

    def view_difficulty(self, s: Session):
        dots = [self.b(s, f"•{i}•" if i == s.draft.pack.difficulty else str(i), "difficulty", arg=i) for i in range(1, 11)]
        return "🎚 Насколько пак сложный? 1 — легко, 10 — очень сложно.", keyboard(
            dots[:5], dots[5:], [self.b(s, "← Назад", "view", arg="about")])

    def view_tags(self, s: Session):
        mine = s.draft.pack.tags
        buttons = [self.b(s, ("✅ " if t in mine else "") + t, "tag", arg=i) for i, t in enumerate(TAGS)]
        return f"🏷 О чём пак?\n\n{esc(cut(', '.join(mine), 500)) or 'Пока ничего не выбрано'}", keyboard(
            *[buttons[i:i + 2] for i in range(0, len(buttons), 2)], [self.b(s, "✏️ Свои", "ask", arg="tags")],
            [self.b(s, "← Назад", "view", arg="about")])

    def tools(self, s: Session, word: str) -> list[list[Btn]]:
        """Общие кнопки раунда, темы и вопроса."""
        b = self.b
        return [[b(s, "⬆️ Выше", "move", arg=-1), b(s, "⬇️ Ниже", "move", arg=1), b(s, "📋 Копия", "copy")],
                self.undo_row(s) + [b(s, f"🗑 {word}", "del")]]

    def round_view(self, s: Session):
        b, rnd = self.b, self.node(s.draft, s.path)
        text = f"{'🏁' if rnd.final else '▫️'} <b>{esc(cut(rnd.name, 200)) or 'Раунд без названия'}</b>\n" + \
            ("Финал: игроки убирают темы, в каждой играет первый вопрос." if rnd.final else f"Тем: {len(rnd.themes)}")
        text += f"\n\n{note}" if (note := self.info_text(rnd.info)) else ""
        nav = self.pager(s, len(rnd.themes))
        rows = [[b(s, f"{cut(t.name, 40) or f'Тема {i + 1}: без названия'} · "
                      f"{sum(q.filled for q in t.questions)}/{len(t.questions)}", "go", (*s.path, i))]
                for i, t in list(enumerate(rnd.themes))[s.page * PAGE:(s.page + 1) * PAGE]]
        fill = [b(s, "⚡ Заполнять подряд", "fill", style="primary")] if self.targets(s.draft, s.path) else []
        return text, keyboard(
            fill, *rows, nav, [b(s, "➕ Тема", "add"), b(s, "📄 Темы текстом", "ask", arg="text")],
            [b(s, "✏️ Название", "ask", arg="name"), b(s, "💬 Комментарий", "ask", arg="comment")],
            [b(s, "💰 Цены", "ask", arg="prices"), b(s, "▫️ Сделать обычным" if rnd.final else "🏁 Сделать финалом", "final")],
            *self.tools(s, "Раунд"), [b(s, "← К паку", "go", ())])

    def theme_view(self, s: Session):
        b, theme = self.b, self.node(s.draft, s.path)
        text = (f"<i>{esc(self.where(s.draft, s.path[:1]))}</i>\n📂 <b>{esc(cut(theme.name, 200)) or 'Тема без названия'}</b>\n\n"
                "Можно сразу прислать вопросы текстом:\n<code>100. Вопрос\nОтвет: ответ</code>")
        text += f"\n\n{note}" if (note := self.info_text(theme.info)) else ""
        nav = self.pager(s, len(theme.questions))
        rows = [[b(s, f"{'✅' if q.filled else '⬜'} {num(q.price)}{' · ' + brief(q.content) if q.content else ''}",
                   "go", (*s.path, i))] for i, q in list(enumerate(theme.questions))[s.page * PAGE:(s.page + 1) * PAGE]]
        fill = [b(s, "⚡ Заполнять подряд", "fill", style="primary")] if self.targets(s.draft, s.path) else []
        return text, keyboard(
            fill, *rows, nav, [b(s, "➕ Вопрос", "add"), b(s, "✏️ Название", "ask", arg="name")],
            [b(s, "💰 Цены", "ask", arg="prices"), b(s, "🔢 По цене", "sort"), b(s, "💬 Комментарий", "ask", arg="comment")],
            *self.tools(s, "Тему"), [b(s, "← К раунду", "go", s.path[:1])])

    def describe(self, draft: Draft, items: list[Item]) -> str:
        out = []
        for item in items:
            if item.type == "text":
                out.append(esc(cut(item.value.strip(), 700)))
                continue
            path = draft.media_path(item)
            state = "ссылка" if not item.is_ref else f"{path.stat().st_size / MB:.1f} МБ" if path.exists() else "файл пропал"
            out.append(f"{KINDS[item.type]} ({state})")
        return "\n".join(out)

    def question_view(self, s: Session):
        b, d, q = self.b, s.draft, self.node(s.draft, s.path)
        body = [f"<i>{esc(self.where(d, s.path[:2]))}</i>\n💰 <b>{num(q.price)}</b> · {TYPES.get(q.type, esc(q.type))}"]
        if q.type.startswith("secret"):
            low, high, step = q.price_set or (q.price, q.price, 0)
            cost = "минимум или максимум раунда" if not high else num(low) if low == high else \
                f"{num(low)}–{num(high)}" + (f", шаг {num(step)}" if step else "")
            theme = "" if q.type == "secretNoQuestion" else f"Тема: {esc(cut(q.theme, 100)) or '—'} · "
            body.append(f"🐱 {theme}цена: {cost}\nОтдать можно "
                        + ("любому, и себе тоже" if q.selection_mode == "any" else "любому, кроме себя"))
        if q.type != "secretNoQuestion":
            full = self.describe(d, q.content)
            full = full if len(full) < 1500 else esc(brief(q.content, 1200))
            body.append("❓ " + (full if q.content else "<i>вопроса ещё нет</i>"))
            if q.answer_type == "select":
                body.append("\n".join(f"{'✅' if label in q.right else '▫️'} {esc(label)}. {esc(brief(items, 80)) or '—'}"
                                      for label, items in q.options) or "<i>вариантов ещё нет</i>")
            else:
                extra = f" ± {q.deviation:g}" if q.answer_type == "number" and q.deviation else ""
                body.append(f"✅ {esc(cut(q.right_text(), 500))}{extra}" if q.right else "✅ <i>ответа ещё нет</i>")
            body += [f"❌ {esc(cut(' / '.join(q.wrong), 300))}"] if q.wrong else []
            body += [f"🎬 После ответа: {self.describe(d, q.answer)}"] if q.answer else []
            body += [f"⏱ На ответ: {q.duration} с"] if q.duration else []
        body.append(self.info_text(q.info))
        if q.filled:
            body.append("\n".join(f"⚠️ {esc(p)}" for p in d.question_problems(q)[:4]))
        mark = {"select": "🔤 Варианты", "point": "🎯 Точка"}.get(q.answer_type, "✅ Ответ")
        secret = [b(s, "🐱 Тема", "ask", arg="secret_theme"), b(s, "🐱 Цена", "ask", arg="secret_price"),
                  b(s, "🐱 Кому", "whom")] if q.type.startswith("secret") else []
        exact = [b(s, "↔️ Допуск", "ask", arg="deviation")] if q.answer_type == "number" else \
            [b(s, "⭕ Размер точки", "view", arg="radius")] if q.answer_type == "point" else []
        count = len(self.node(d, s.path[:2]).questions)
        step = [b(s, "‹ Пред.", "go", (*s.path[:2], s.path[2] - 1))] if s.path[2] else []
        step += [b(s, "След. ›", "go", (*s.path[:2], s.path[2] + 1))] if s.path[2] + 1 < count else []
        text = "\n\n".join(filter(None, body))
        return text if size(text) < 3900 else self.shorten(s), keyboard(
            [b(s, "❓ Вопрос", "view", arg="content~q"),
             b(s, mark, "view", arg="options") if q.answer_type == "select" else b(s, mark, "ask", arg="answer")],
            secret, [b(s, "🎭 Тип", "view", arg="type"), b(s, "🔢 Вид ответа", "view", arg="answers"), b(s, "💰 Цена", "ask", arg="price")],
            [*exact, b(s, "❌ Незачёт", "ask", arg="wrong"), b(s, "⏱ Время", "ask", arg="time")],
            [b(s, "🎬 Показать после ответа", "view", arg="content~a")],
            [b(s, "💬 Комментарий", "ask", arg="comment"), b(s, "🤫 Ведущему", "ask", arg="showman"), b(s, "📚 Источник", "ask", arg="sources")],
            [b(s, "👁 Посмотреть, как в игре", "preview")], step, *self.tools(s, "Вопрос"),
            [b(s, "← К теме", "go", s.path[:2])])

    def shorten(self, s: Session) -> str:
        q = self.node(s.draft, s.path)
        return f"💰 <b>{num(q.price)}</b>\n\n❓ {esc(brief(q.content, 1200))}\n\n✅ {esc(cut(q.right_text(), 500))}"

    def view_type(self, s: Session):
        q = self.node(s.draft, s.path)
        return ("🎭 <b>Тип вопроса</b>\n\nОбычный: кто первый нажал. В финале обычный вопрос играют все со ставками.", keyboard(
            *[[self.b(s, ("• " if key == q.type else "") + name, "type", arg=key)] for key, name in TYPES.items()],
            [self.b(s, "← К вопросу", "go")]))

    def view_answers(self, s: Session):
        q = self.node(s.draft, s.path)
        return ("🔢 <b>Как отвечать</b>\n\nВарианты, число и точку проверяю я сам, текст — ведущий.", keyboard(
            *[[self.b(s, ("• " if key == q.answer_type else "") + name, "answers", arg=key)] for key, name in ANSWERS.items()],
            [self.b(s, "← К вопросу", "go")]))

    def view_radius(self, s: Session):
        return "⭕ Насколько близко к точке надо попасть?", keyboard(
            [self.b(s, name, "radius", arg=value) for value, name in RADII.items()], [self.b(s, "← К вопросу", "go")])

    def view_options(self, s: Session):
        b, q = self.b, self.node(s.draft, s.path)
        rows = [[b(s, f"{'✅' if label in q.right else '▫️'} {label}. {brief(items, 30) or '—'}", "right", arg=i),
                 b(s, "✏️", "view", arg=f"content~o{i}"), b(s, "🗑", "delopt", arg=i)]
                for i, (label, items) in enumerate(q.options[:26])]
        text = "🔤 <b>Варианты ответа</b>\n\nНажми на правильный. ✏️ — поменять или поставить картинку."
        return text, keyboard(*rows, [b(s, "📝 Прислать списком", "ask", arg="option"), b(s, "➕ Вариант", "addopt")],
                              [b(s, "← К вопросу", "go")])

    def view_content(self, s: Session):
        b, items = self.b, self.items(s.draft, s.path, s.arg)
        title = {"q": "❓ Вопрос", "a": "🎬 После ответа"}.get(s.arg) or \
            f"🔤 Вариант {self.node(s.draft, s.path).options[int(s.arg[1:])][0]}"
        body = "\n".join(f"{i}. {self.describe(s.draft, [item])}" for i, item in enumerate(items, 1))
        rows = [b(s, f"{i + 1} {'✏️' if x.type == 'text' else KINDS[x.type][0]}", "view", arg=f"item~{s.arg}~{i}")
                for i, x in enumerate(items[:60])]
        back = b(s, "← К вариантам", "view", arg="options") if s.arg.startswith("o") else b(s, "← К вопросу", "go")
        hint = "Пришли текст или картинку — заменю." if s.arg.startswith("o") else \
            f"Пришли, что добавить. {CONTENT_HINT} Музыку и видео можно сразу обрезать: подпиши <code>0:15-0:40</code>."
        return cut_html(f"<b>{title}</b>\n\n{body or '<i>пусто</i>'}\n\n{hint}", f"<b>{title}</b>\n\n{hint}"), keyboard(
            *[rows[i:i + 5] for i in range(0, len(rows), 5)],
            ([b(s, "🧹 Убрать всё", "wipe", arg=s.arg)] if items else []) + self.undo_row(s), [back])

    def view_item(self, s: Session):
        b, (part, index) = self.b, s.arg.split("~")
        items, i = self.items(s.draft, s.path, part), int(index)
        item = items[i]
        extra = [b(s, "✏️ Изменить", "ask", arg=f"edit_text~{s.arg}")] if item.type == "text" else \
            [b(s, "✂️ Обрезать", "ask", arg=f"trim~{s.arg}")] if item.type in ("audio", "video") and item.is_ref else []
        shown = f"\n⏱ Показывать {item.duration:g} с" if item.duration else ""
        after = "сначала это, потом следующее" if item.wait else "вместе со следующим"
        return cut_html(f"{self.describe(s.draft, [item])}{shown}", KINDS.get(item.type, "Текст")), keyboard(
            extra + [b(s, "⏱ Время показа", "ask", arg=f"seconds~{s.arg}")],
            [b(s, "👁 Показать", "showitem", arg=s.arg)] if item.is_ref else [],
            [b(s, f"🔗 {after}", "wait", arg=s.arg)] if i < len(items) - 1 else [],
            [b(s, "⬆️ Выше", "mvitem", arg=f"{s.arg}~-1"), b(s, "⬇️ Ниже", "mvitem", arg=f"{s.arg}~1"),
             b(s, "🗑 Убрать", "delitem", arg=s.arg)], [b(s, "← Назад", "view", arg=f"content~{part}")])

    def view_list(self, s: Session):
        """Найденное или список ошибок: s.found = [(путь, текст)]."""
        nav = self.pager(s, len(s.found), 10)
        part = s.found[s.page * 10:(s.page + 1) * 10]
        title = f"🔍 Проверка: {len(s.found)}" if s.arg == "check" else f"🔎 Нашлось: {len(s.found)}"
        text, rows = [], []
        for n, (path, what) in enumerate(part, s.page * 10 + 1):
            place = parse_path(path)
            text.append(f"{n}. <i>{esc(self.where(s.draft, place)) or 'Пак'}</i>: {esc(cut(what, 120))}")
            rows.append(self.b(s, str(n), "go", place))
        press = [self.b(s, "🗜 Привести медиа к нормам SIGame", "normalize")] \
            if s.arg == "check" and self.oversize(s.draft) else []
        return f"<b>{title}</b>\n\n" + ("\n".join(text) or "Всё в порядке 🎉") + ("\n\nНажми на номер, чтобы перейти." if rows else ""), \
            keyboard(rows[:5], rows[5:], nav, press, [self.b(s, "← К паку", "go", ())])

    # --- «заполнять подряд» ----------------------------------------------------------

    @staticmethod
    def targets(draft: Draft, scope: tuple[int, ...] = ()) -> list[tuple[int, ...]]:
        """Что ещё не заполнено: (раунд, тема) — нет названия, (раунд, тема, вопрос) — нет вопроса или ответа."""
        out: list[tuple[int, ...]] = []
        for r, rnd in enumerate(draft.pack.rounds):
            for t, theme in enumerate(rnd.themes):
                if (r, t)[:len(scope)] != scope[:2]:
                    continue
                out += [] if theme.name else [(r, t)]
                out += [(r, t, i) for i, q in enumerate(theme.questions) if not q.filled]
        return out

    async def advance(self, s: Session, skip: bool = False) -> None:
        """Следующее незаполненное место. Текущее пропускаем, только если просили."""
        now = s.filling
        left = [p for p in self.targets(s.draft) if p > now or p == now and not skip]
        if not left:
            self.go(s, path=s.path[:1])
            s.note = "🎉 Дальше всё заполнено!"
            return
        s.filling = s.path = left[0]
        s.view, s.arg = "node", ""
        s.ask = Ask("fill", s.path)
        if len(s.path) == 3 and self.node(s.draft, s.path).content:
            await self.send_grid(s, s.path)

    def fill_view(self, s: Session):
        b, path = self.b, s.filling
        left = len(self.targets(s.draft))
        head = f"⚡ <i>{esc(self.where(s.draft, path))}</i> · осталось {left}\n\n"
        stop = [b(s, "⏭ Пропустить", "skip"), b(s, "⏹ Хватит", "cancel")]
        if len(path) == 2:
            return head + "📂 Как называется тема?", keyboard(stop)
        q = self.node(s.draft, path)
        full = b(s, "🛠 Все настройки вопроса", "go", path)
        if not q.content:
            return head + f"❓ Пришли вопрос. {CONTENT_HINT}\n\nОтвет можно сразу, отдельной строкой: <code>Ответ: …</code>", \
                keyboard(stop, [full])
        return cut_html(f"{head}❓ {self.describe(s.draft, q.content)}\n\n{self.answer_hint(q)}", head + self.answer_hint(q)), \
            keyboard(stop, [full])

    @staticmethod
    def answer_hint(q: Question) -> str:
        if q.answer_type == "select":
            return ASKS["option"]
        if q.answer_type == "number":
            return "✅ Пришли правильное число. Можно с допуском: <code>1961 ± 2</code>."
        if q.answer_type == "point":
            return "🎯 Пришли клетку с сетки, например <code>Д7</code>, или точку в долях картинки: <code>0.35 0.6</code>."
        return "✅ Пришли правильный ответ. Если верных несколько, каждый с новой строки."

    # --- нажатия -----------------------------------------------------------------------

    async def on_callback(self, query: CallbackQuery) -> str | None:
        _, ident, action, rest = query.data.split(":", 3)
        rev, path, arg = rest.split(",", 2)
        s = self.session(query.from_user)
        if s.lock.locked():
            return "Подожди, ещё обрабатываю"
        async with s.lock:
            pressed = None
            if query.message:
                pressed = query.message.message_id
                if action != "openlib":
                    s.message = s.message or pressed
            if ident != "-":
                draft = self.drafts.all.get(ident)
                if draft is None or draft.owner != s.user:
                    self.go(s, "home", ())
                    await self.render(s)
                    return "Этого черновика больше нет"
                if action != "open" and int(rev) != draft.rev:
                    if s.draft is not draft:
                        s.draft = draft
                        self.go(s, "node", ())
                    await self.render(s, fresh=s.message != pressed)
                    return "Экран устарел, показываю свежий"
                s.draft = draft
            elif action in ("view", "create", "ask", "cancel", "page", "openlib") \
                    and (action != "view" or arg in ("home", "new")) and (action != "ask" or arg == "siq"):
                s.draft, s.path = None, ()
            else:
                return None
            try:
                place = parse_path(path)
                if s.draft:
                    self.node(s.draft, place)
                result = await getattr(self, f"do_{action}")(s, place, arg)
            except PackError as e:
                await self.render(s)
                return Alert(cut(str(e), 190))
            except IndexError:
                result = "Этого места в паке уже нет"
            await self.render(s, fresh=s.message is None or s.message != pressed)
            return result

    async def do_view(self, s: Session, path, arg: str) -> None:
        view, _, rest = arg.partition("~")
        if view not in ("home", "new", "about", "difficulty", "tags", "delete", "type", "answers", "radius", "options",
                        "content", "item"):
            raise PackError("Такого экрана нет.")
        if view == "new":
            s.draft = None
        self.go(s, view, path, rest)

    async def do_go(self, s: Session, path, arg: str) -> None:
        self.go(s, "node", path)

    async def do_open(self, s: Session, path, arg: str) -> None:
        self.go(s, "node", ())

    async def do_page(self, s: Session, path, arg: str) -> None:
        s.page = max(0, int(arg))

    async def do_ask(self, s: Session, path, arg: str) -> None:
        kind, _, rest = arg.partition("~")
        if kind not in ASKS and kind != "answer":
            raise PackError("Не знаю такого.")
        s.filling, s.path = None, path
        s.ask = Ask(kind, path, rest)
        if kind == "answer":
            await self.send_grid(s, path)

    async def do_cancel(self, s: Session, path, arg: str) -> None:
        if s.ask and s.ask.kind == "new":
            s.view = "new"
        if s.filling is not None:
            self.go(s, "node", s.filling[:2])
        s.ask = s.filling = None

    async def do_create(self, s: Session, path, arg: str) -> None:
        s.draft = None
        s.ask = Ask("new", arg=arg)

    async def do_openlib(self, s: Session, path, arg: str) -> str | None:
        if arg not in self.offers.get(s.user, ()) or not (self.hub.library.root / Path(arg).name / "pack.siq").exists():
            return "Пришли этот пак ещё раз"
        await self.drop_screen(s)
        await self.open_siq(s, self.hub.library.root / arg / "pack.siq")
        return None

    async def do_undo(self, s: Session, path, arg: str) -> str:
        s.ask = s.filling = None
        return "Вернул как было" if s.draft.undo() else "Отменять больше нечего"

    async def do_drop(self, s: Session, path, arg: str) -> str:
        if not self.hub.access.delete_drafts(s.user):
            raise PackError("Удалять паки может только владелец бота.")
        self.drafts.delete(s.draft)
        self.go(s, "home", ())
        return "Удалил"

    async def do_fill(self, s: Session, path, arg: str) -> None:
        s.filling = path
        await self.advance(s)

    async def do_skip(self, s: Session, path, arg: str) -> None:
        if s.filling is not None:
            await self.advance(s, skip=True)

    async def do_clear(self, s: Session, path, arg: str) -> str | None:
        if not s.ask or s.ask.kind not in CLEARABLE:
            return None
        kind, s.ask = s.ask.kind, None
        with s.draft.change() as pack:
            obj = self.node(s.draft, path)
            if kind == "logo":
                pack.logo = ""
            elif kind in ("tags", "wrong"):
                setattr(obj, kind, [])
            else:
                key = {"comment": "comments"}.get(kind, kind)
                setattr(obj.info, key, [] if kind in ("authors", "sources") else "")
        return "Очистил"

    async def do_age(self, s: Session, path, arg: str) -> None:
        with s.draft.change() as pack:
            now = AGES.index(pack.restriction) if pack.restriction in AGES else -1
            pack.restriction = AGES[(now + 1) % len(AGES)]

    async def do_difficulty(self, s: Session, path, arg: str) -> None:
        with s.draft.change() as pack:
            pack.difficulty = number(arg, 1, 10)
        self.go(s, "about", ())

    async def do_tag(self, s: Session, path, arg: str) -> None:
        with s.draft.change() as pack:
            tag = TAGS[int(arg)]
            pack.tags.remove(tag) if tag in pack.tags else pack.tags.append(tag)

    # структура

    async def do_add(self, s: Session, path, arg: str) -> None:
        with s.draft.change() as pack:
            node = self.node(s.draft, path)
            if len(path) == 0:
                last = pack.rounds[-1] if pack.rounds else None
                if arg == "final":
                    new = Round("Финал", True)
                    pack.rounds.append(new)
                else:  # обычный раунд встаёт перед финалом
                    at = len(pack.rounds) - 1 if last and last.final else len(pack.rounds)
                    new = Round(f"Раунд {at + 1}")
                    pack.rounds.insert(at, new)
                path = (next(i for i, r in enumerate(pack.rounds) if r is new),)
            elif len(path) == 1:
                shape = [q.price for q in node.themes[-1].questions] if node.themes else \
                    [0] if node.final else [100 * (path[0] + 1) * k for k in range(1, 6)]
                node.themes.append(Theme("", [Question(p) for p in shape]))
                path = (*path, len(node.themes) - 1)
            else:
                node.questions.append(Question(next_price(pack.rounds[path[0]], node, path[0])))
                path = (*path, len(node.questions) - 1)
        self.go(s, "node", path)
        if len(path) == 2:
            s.ask = Ask("name", path)

    async def do_del(self, s: Session, path, arg: str) -> str:
        with s.draft.change():
            del self.siblings(s.draft, path)[path[-1]]
        self.go(s, "node", path[:-1])
        return "Удалил. Вернуть можно кнопкой «Отменить»"

    async def do_copy(self, s: Session, path, arg: str) -> str:
        with s.draft.change():
            items = self.siblings(s.draft, path)
            items.insert(path[-1] + 1, copy.deepcopy(items[path[-1]]))
        self.go(s, "node", (*path[:-1], path[-1] + 1))
        return "Это копия"

    async def do_move(self, s: Session, path, arg: str) -> str | None:
        """Внутри списка, а с края — в соседнюю тему или раунд."""
        step, i = 1 if arg == "1" else -1, path[-1]
        with s.draft.change():
            items = self.siblings(s.draft, path)
            if 0 <= i + step < len(items):
                items.insert(i + step, items.pop(i))
                self.go(s, "node", (*path[:-1], i + step))
                return None
            parent = path[:-1]
            if not parent or not 0 <= parent[-1] + step < len(self.siblings(s.draft, parent)):
                return "Дальше некуда"
            parent = (*parent[:-1], parent[-1] + step)
            target = getattr(self.node(s.draft, parent), ("themes", "questions")[len(parent) - 1])
            at = 0 if step > 0 else len(target)
            target.insert(at, items.pop(i))
        self.go(s, "node", (*parent, at))
        return "Перенёс в соседнюю тему" if len(path) == 3 else "Перенёс в соседний раунд"

    async def do_final(self, s: Session, path, arg: str) -> None:
        with s.draft.change():
            rnd = self.node(s.draft, path)
            rnd.final = not rnd.final

    async def do_sort(self, s: Session, path, arg: str) -> str:
        with s.draft.change():
            self.node(s.draft, path).questions.sort(key=lambda q: q.price)
        return "Расставил по цене"

    # вопрос

    async def do_type(self, s: Session, path, arg: str) -> None:
        if arg not in TYPES:
            raise PackError("Такого типа нет.")
        with s.draft.change():
            q = self.node(s.draft, path)
            q.type = arg
            if arg.startswith("secret"):
                q.price_set = q.price_set or (q.price, q.price, 0)
                q.theme = q.theme or ("" if arg == "secretNoQuestion" else self.node(s.draft, path[:2]).name)
            else:
                q.price_set, q.theme, q.selection_mode = None, "", "exceptCurrent"
        self.go(s, "node", path)

    async def do_answers(self, s: Session, path, arg: str) -> None:
        if arg not in ANSWERS:
            raise PackError("Такого вида ответа нет.")
        q = self.node(s.draft, path)
        if arg == "point" and q.image() is None:
            raise PackError("Сначала добавь в вопрос картинку, на которой искать.")
        if arg != q.answer_type:
            with s.draft.change():
                q = self.node(s.draft, path)
                q.answer_type, q.right, q.options, q.deviation = arg, [], [], 0.08 if arg == "point" else 0.0
        self.go(s, "node", path)
        if not q.right:
            await self.do_ask(s, path, "option" if arg == "select" else "answer")

    async def do_radius(self, s: Session, path, arg: str) -> None:
        with s.draft.change():
            self.node(s.draft, path).deviation = float(arg if arg in RADII else "0.08")
        self.go(s, "node", path)
        await self.show_point(s, path)

    async def do_whom(self, s: Session, path, arg: str) -> None:
        with s.draft.change():
            q = self.node(s.draft, path)
            q.selection_mode = "exceptCurrent" if q.selection_mode == "any" else "any"

    async def do_right(self, s: Session, path, arg: str) -> None:
        with s.draft.change():
            q = self.node(s.draft, path)
            q.right = [q.options[int(arg)][0]]

    async def do_addopt(self, s: Session, path, arg: str) -> None:
        with s.draft.change():
            q = self.node(s.draft, path)
            if len(q.options) >= 26:
                raise PackError("Больше 26 вариантов нельзя.")
            q.options.append((next(x for x in LETTERS if x not in dict(q.options)), []))
        self.go(s, "content", path, f"o{len(q.options) - 1}")

    async def do_delopt(self, s: Session, path, arg: str) -> None:
        with s.draft.change():
            q = self.node(s.draft, path)
            right = [i for i, (label, _) in enumerate(q.options) if label in q.right and i != int(arg)]
            keep = [i for i in range(len(q.options)) if i != int(arg)]
            q.options = [(LETTERS[n], q.options[i][1]) for n, i in enumerate(keep)]
            q.right = [LETTERS[keep.index(i)] for i in right]

    async def do_wipe(self, s: Session, path, arg: str) -> None:
        with s.draft.change():
            self.items(s.draft, path, arg).clear()

    async def do_delitem(self, s: Session, path, arg: str) -> None:
        part, index = arg.split("~")
        with s.draft.change():
            del self.items(s.draft, path, part)[int(index)]
        self.go(s, "content", path, part)

    async def do_mvitem(self, s: Session, path, arg: str) -> str | None:
        part, index, step = arg.split("~")
        i, to = int(index), int(index) + int(step)
        items = self.items(s.draft, path, part)
        if not 0 <= to < len(items):
            return "Дальше некуда"
        with s.draft.change():
            items = self.items(s.draft, path, part)
            items.insert(to, items.pop(i))
        self.go(s, "item", path, f"{part}~{to}")
        return None

    async def do_wait(self, s: Session, path, arg: str) -> None:
        part, index = arg.split("~")
        with s.draft.change():
            item = self.items(s.draft, path, part)[int(index)]
            item.wait = not item.wait

    # проверка и выдача

    async def do_check(self, s: Session, path, arg: str) -> None:
        self.go(s, "list", (), "check")
        s.found = s.draft.problems()

    def oversize(self, draft: Draft) -> list[Item]:
        return [i for i in draft.pack.items() if i.is_ref and i.type in ("image", "audio", "video")
                and draft.media_path(i).exists() and draft.item_problems(i)]

    async def do_normalize(self, s: Session, path, arg: str) -> str:
        """Сжимает всё, что больше или не того формата, чем советует SIQuester."""
        draft, failed = s.draft, 0
        todo = {(i.type, i.value) for i in self.oversize(draft)}
        done: dict[tuple[str, str], Item] = {}
        async with self.busy(s, "🗜 Сжимаю медиа") as say:
            for n, (kind, value) in enumerate(sorted(todo), 1):
                await say(f"🗜 Сжимаю медиа: {n}/{len(todo)}")
                try:
                    async with self.heavy:
                        done[kind, value] = await draft.add_media(draft.media_path(Item(kind, value)), kind)
                except PackError as e:
                    log.warning("не сжалось %s: %s", value, e)
                    failed += 1
        with draft.change() as pack:
            for item in pack.items():
                if new := done.get((item.type, item.value)):
                    item.type, item.value = new.type, new.value
        s.found, s.page = draft.problems(), 0
        s.note = f"🗜 Сжал файлов: {len(done)}" + (f", не получилось: {failed}" if failed else "")
        return "Готово"

    @contextlib.asynccontextmanager
    async def busy(self, s: Session, text: str):
        """Сообщение «подожди», которое потом убирается."""
        note = await self.hub.tg(SendMessage(chat_id=s.user, text=text))
        last = time.monotonic()

        async def say(new: str) -> None:
            nonlocal last
            if time.monotonic() - last > 3:
                last = time.monotonic()
                await self.hub.tg.soft(EditMessageText(chat_id=s.user, message_id=note.message_id, text=new))
        try:
            yield say
        finally:
            await self.hub.tg.soft(DeleteMessage(chat_id=s.user, message_id=note.message_id))

    async def build(self, s: Session) -> Path:
        folder = self.data / "exports" / s.draft.id
        await asyncio.to_thread(clean, folder)
        return await asyncio.to_thread(s.draft.build, folder / s.draft.file_name())

    async def do_export(self, s: Session, path, arg: str) -> str | None:
        async with self.busy(s, "💾 Собираю пак…"):
            file = await self.build(s)
            weight = file.stat().st_size / MB
            bad = len(s.draft.problems())
            warn = f"\n⚠️ Замечаний: {bad}, посмотри «Проверку»." if bad else ""
            if weight < 49:
                await self.hub.tg(SendDocument(chat_id=s.user, document=FSInputFile(file, file.name),
                                               caption=f"✅ «{esc(cut(s.draft.pack.name, 200))}», {weight:.1f} МБ{warn}"))
                await asyncio.to_thread(clean, file.parent)
            else:
                await self.hub.tg(SendMessage(chat_id=s.user, text=(
                    f"✅ Пак собран, но весит {weight:.0f} МБ, а боту можно отправлять файлы до 50 МБ. Он лежит на компьютере "
                    f"с ботом: <code>{esc(file)}</code>.\nИли сожми медиа в «Проверке» и скачай снова.{warn}")))
        await self.drop_screen(s)  # экран — под файлом
        return None

    async def do_publish(self, s: Session, path, arg: str) -> str | None:
        """Кладёт пак в библиотеку бота, а если человек сидит в лобби — сразу в игру."""
        draft = s.draft
        game = next((g for g in self.hub.of_user(s.user) if g.status == "lobby" and not g.preparing), None)
        async with self.busy(s, "🎲 Готовлю пак к игре…"):
            file = await self.build(s)
            try:
                if game:
                    if error := await self.hub.use_pack(game, file):
                        raise PackError(error)
                    stored = game.pack
                else:
                    stored = await self.hub.library.add(file)
            finally:
                await asyncio.to_thread(clean, file.parent)
            old = draft.published
            if old != stored.id:
                draft.set_published(stored.id)
                if old and not any(g.pack and g.pack.id == old for g in self.hub.games.values()):
                    self.hub.library.remove(old)  # прошлая версия этого же черновика
        where = "Он уже выбран в твоей игре." if game else "В группе: /game → «📦 Пак»."
        s.note = f"🎲 Пак «{esc(cut(stored.pack.name, 200))}» готов к игре, вопросов {stored.pack.question_count}. {where}"
        return None

    async def do_dump(self, s: Session, path, arg: str) -> None:
        data = plaintext.dump(s.draft.pack.rounds).encode("utf-8-sig")
        await self.hub.tg(SendDocument(chat_id=s.user, document=BufferedInputFile(
            data, Path(s.draft.file_name()).stem + ".txt"), caption="📃 Все вопросы текстом"))
        await self.drop_screen(s)

    # --- показ --------------------------------------------------------------------------

    async def send_item(self, s: Session, item: Item, caption: str = "") -> None:
        path, common = s.draft.media_path(item), {"chat_id": s.user, "caption": caption or None}
        if not item.is_ref or item.type == "html" or not path.exists():
            await self.hub.tg(SendMessage(chat_id=s.user, text=caption or self.describe(s.draft, [item])))
            return
        file = FSInputFile(path, f"media{path.suffix}")
        await self.drop_screen(s)
        try:
            if item.type == "image":
                still, data = await asyncio.to_thread(photo_bytes, path)
                await self.hub.tg(SendPhoto(photo=BufferedInputFile(data, "media.jpg"), **common) if still
                                  else SendAnimation(animation=file, **common))
            else:
                await self.hub.tg(SendVideo(video=file, supports_streaming=True, **common) if item.type == "video"
                                  else SendAudio(audio=file, **common))
        except (TelegramBadRequest, OSError):
            await self.hub.tg(SendDocument(document=file, **common))

    async def do_showitem(self, s: Session, path, arg: str) -> None:
        part, index = arg.split("~")
        await self.send_item(s, self.items(s.draft, path, part)[int(index)])
        await self.drop_screen(s)

    async def do_preview(self, s: Session, path, arg: str) -> None:
        q = self.node(s.draft, path)
        theme = self.node(s.draft, path[:2])

        async def show(items: list[Item], head: str, tail: str = "") -> None:
            texts = [esc(cut(i.value.strip(), 3000)) for i in items if i.type == "text"]
            text = "\n\n".join(filter(None, [head, *texts, tail]))
            await self.hub.tg(SendMessage(chat_id=s.user, text=text if size(text) < 4000 else head))
            for item in items:
                if item.type != "text":
                    await self.send_item(s, item)
        await show(q.content, f"❓ <b>{esc(cut(theme.name, 200))}</b> · <b>{num(q.price)}</b>",
                   "\n".join(f"<b>{esc(label)}.</b> {esc(cut(q.option_text(label), 200)) or '🖼'}" for label, _ in q.options))
        for label, items in q.options:
            for item in items:
                if item.type != "text":
                    await self.send_item(s, item, f"<b>{esc(label)}</b>")
        note = f"💬 <i>{esc(cut(q.comments, 500))}</i>" if q.comments else ""
        await show(q.answer, f"✅ Ответ: <b>{esc(cut(q.right_text(), 500)) or '—'}</b>", note)
        await self.show_point(s, path)
        await self.drop_screen(s)

    async def show_point(self, s: Session, path) -> None:
        q = self.node(s.draft, path)
        if q.answer_type == "point" and q.point() and q.image() and s.draft.media_path(q.image()).exists():
            picture = await asyncio.to_thread(grid.draw_answer, s.draft.media_path(q.image()), q.point(), q.deviation)
            await self.hub.tg(SendPhoto(chat_id=s.user, photo=BufferedInputFile(picture, "point.jpg"), caption="🎯 Вот сюда"))
            await self.drop_screen(s)

    async def send_grid(self, s: Session, path) -> None:
        """Для точки на картинке — картинка с сеткой, чтобы назвать клетку."""
        q = self.node(s.draft, path)
        if len(path) == 3 and q.answer_type == "point" and q.image() and s.draft.media_path(q.image()).exists():
            picture = await asyncio.to_thread(grid.draw_grid, s.draft.media_path(q.image()))
            await self.hub.tg(SendPhoto(chat_id=s.user, photo=BufferedInputFile(picture, "grid.jpg")))
            await self.drop_screen(s)

    # --- сообщения -------------------------------------------------------------------------

    async def open(self, user) -> None:
        """/create"""
        s = self.session(user)
        async with s.lock:
            self.go(s, "home", ())
            await self.render(s, fresh=True)

    def wants_siq(self, user: int) -> bool:
        s = self.sessions.get(user)
        return bool(s and s.ask and s.ask.kind == "siq")

    def wants_text(self, user: int) -> bool:
        """Редактор задал вопрос и ждёт ответа текстом, а не пак."""
        s = self.sessions.get(user)
        return bool(s and s.ask and s.ask.kind != "siq")

    async def on_message(self, message: Message) -> bool:
        """Сообщение в личке. → True, если оно было редактору."""
        s = self.sessions.get(message.from_user.id)
        if s is None or not (s.ask or s.draft):
            return False
        async with s.lock:  # альбомы и длинные тексты разбираем по порядку
            if not (s.ask or s.draft):
                return False
            if s.draft and s.draft.id not in self.drafts.all:
                self.go(s, "home", ())
            try:
                await self.accept(s, message)
            except PackError as e:
                s.note = f"⚠️ {esc(e)}"
            except IndexError:
                s.ask = s.filling = None
                s.note = "⚠️ Этого места в паке уже нет."
            except Exception:
                log.exception("редактор")
                s.note = "⚠️ Что-то пошло не так. Попробуй ещё раз."
            await self.render(s, fresh=True)
            return True

    async def accept(self, s: Session, message: Message) -> None:
        ask, text = s.ask, (message.text or "").strip()
        if ask is None:
            await self.accept_loose(s, message, text)
            return
        if ask.kind == "fill":
            await self.accept_fill(s, message, text)
            return
        if ask.kind in ("siq", "logo", "text"):
            await getattr(self, f"got_{ask.kind}")(s, message, text)
            return
        if not text:
            raise PackError("Здесь нужен текст.")
        await getattr(self, f"got_{ask.kind}")(s, ask, text)
        if s.ask is ask:  # обработчик мог спросить следующее
            s.ask = None

    async def accept_loose(self, s: Session, message: Message, text: str) -> None:
        """Прислали что-то без вопроса с нашей стороны — кладём туда, что открыто."""
        if s.view in ("content", "item"):
            s.view, s.arg = "content", s.arg.split("~")[0]
            await self.put(s, s.path, s.arg, message)
        elif s.view == "options" and text:
            await self.got_option(s, Ask("option", s.path), text)
        elif len(s.path) == 3 and s.view == "node":
            q = self.node(s.draft, s.path)
            if not text or not q.content:
                await self.put_question(s, s.path, message, text)
            elif not q.right:
                await self.put_answer(s, s.path, text)
            else:
                raise PackError("Вопрос и ответ уже есть. Нажми, что поменять.")
        elif len(s.path) == 2 and s.view == "node" and text:
            self.merge(s, s.path, plaintext.parse(text, s.path[0] + 1))
        else:
            raise PackError("Не понял, куда это. Выбери кнопкой, что поменять, или открой вопрос.")

    async def accept_fill(self, s: Session, message: Message, text: str) -> None:
        path = s.filling
        if len(path) == 2:
            if not text:
                raise PackError("Название темы нужно текстом.")
            with s.draft.change():
                self.node(s.draft, path).name = cut(" ".join(text.split()), 200)
        elif not self.node(s.draft, path).content or not text:
            await self.put_question(s, path, message, text)
        else:
            await self.put_answer(s, path, text)
        await self.advance(s)

    async def put_question(self, s: Session, path, message: Message, text: str) -> None:
        """Содержание вопроса; строка «Ответ: …» сразу уходит в ответ."""
        if text and re.search(r"^\s*ответ\s*:", text, re.I | re.M):
            new = plaintext.parse(f"Тема: x\n100. {text}")[0].themes[0].questions[0]
            if new.content:
                with s.draft.change():
                    q = self.node(s.draft, path)
                    for item in new.content:
                        append_item(q.content, item)
                    q.wrong += new.wrong
                    q.info.sources += new.info.sources
                    q.info.comments = q.info.comments or new.info.comments
                if new.right:
                    await self.put_answer(s, path, "\n".join(new.right))
                return
        await self.put(s, path, "q", message)

    async def put(self, s: Session, path, part: str, message: Message) -> None:
        """Добавляет сообщение (текст и медиа) в содержание."""
        new: list[Item] = []
        file, kind = attachment(message)
        text, span = (message.text or message.caption or "").strip(), None
        if file and kind is None:
            raise PackError("Такой файл в вопрос не вставить. Подойдут картинки, музыка и видео.")
        if file and kind in ("audio", "video") and ":" in text and (m := SPAN.fullmatch(text)):
            span, text = seconds_span(m), ""
        if text:
            new.append(Item("text", text))
        if file:
            async with self.busy(s, "⏳ Обрабатываю файл…"):
                new.append(await self.receive(s, message, kind, span))
        if not new:
            raise PackError("Это в вопрос не вставить. " + CONTENT_HINT)
        with s.draft.change():
            items = self.items(s.draft, path, part)
            if items is None:
                raise IndexError
            if part.startswith("o"):  # вариант — это что-то одно
                items[:] = new[-1:]
            else:
                for item in new:
                    append_item(items, item)

    async def receive(self, s: Session, message: Message, kind: str, span=None) -> Item:
        target = self.data / "tmp" / secrets.token_hex(8)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            await self.downloader.fetch(message, target)
            async with self.heavy:
                return await s.draft.add_media(target, kind, span)
        except TelegramAPIError as e:
            raise PackError("Телеграм не отдал файл, попробуй прислать ещё раз.") from e
        finally:
            target.unlink(missing_ok=True)

    async def put_answer(self, s: Session, path, text: str) -> None:
        kind = self.node(s.draft, path).answer_type
        if kind == "select":
            await self.got_option(s, Ask("option", path), text)
            return
        point = None
        if kind == "point":
            q = self.node(s.draft, path)
            if q.image() is None or not s.draft.media_path(q.image()).exists():
                raise PackError("В вопросе нет картинки.")
            point = await asyncio.to_thread(cell_center, s.draft, q, text)
            if point is None:
                raise PackError("Не нашёл такую клетку. Напиши букву и число, например Д7.")
        with s.draft.change():
            q = self.node(s.draft, path)
            if kind == "point":
                set_point(s.draft, q, *point)
            elif kind == "number":
                m = re.fullmatch(r"\s*([-+−]?\d[\d\s]*(?:[.,]\d+)?)\s*(?:(?:±|\+-|\+/-)\s*(\d+(?:[.,]\d+)?))?\s*", text)
                if not m:
                    raise PackError("Нужно число, например 1961 или 1961 ± 2.")
                q.right = [re.sub(r"\s", "", m[1]).replace("−", "-").replace(",", ".")]
                q.deviation = float(m[2].replace(",", ".")) if m[2] else q.deviation
            else:
                q.right = plaintext.split_answers(re.sub(r"^\s*ответ\s*:\s*", "", text, flags=re.I))
                if not q.right:
                    raise PackError("Пустой ответ.")
        if kind == "point":
            await self.show_point(s, path)

    def merge(self, s: Session, path: tuple[int, ...], rounds: list[Round]) -> None:
        """Кладёт разобранные раунды в пак, темы — в раунд, вопросы — в тему."""
        themes = [t for r in rounds for t in r.themes]
        questions = [q for t in themes for q in t.questions]
        with s.draft.change() as pack:
            if len(path) == 2:
                target = self.node(s.draft, path)
                for q in questions:  # сначала занимаем пустые вопросы с той же ценой
                    free = next((i for i, x in enumerate(target.questions)
                                 if x.price == q.price and not x.content and not x.right), None)
                    if free is None:
                        target.questions.append(q)
                    else:
                        target.questions[free] = q
            elif len(path) == 1:
                self.node(s.draft, path).themes += [t for t in themes if t.questions]
            else:
                for rnd in rounds:
                    rnd.name = rnd.name or ("Финал" if rnd.final else f"Раунд {len(pack.rounds) + 1}")
                    pack.rounds.append(rnd)
        s.note = f"✅ Добавил вопросов: {len(questions)}"

    async def do_addtext(self, s: Session, path, arg: str) -> None:
        if s.ask and s.ask.kind == "text" and s.ask.buffer:
            self.merge(s, path, plaintext.parse(s.ask.buffer, (path[0] if path else len(s.draft.pack.rounds)) + 1))
            self.go(s, "node", path)

    async def open_siq(self, s: Session, file: Path) -> None:
        """Чужой .siq → новый черновик или, если пак уже открыт, его раунды — в конец."""
        into, draft = s.draft, None
        async with self.busy(s, "📂 Разбираю пак…"):
            try:
                draft = into or self.drafts.create(s.user, s.name, [])
                pack = await asyncio.to_thread(draft.read_siq, file)
                with draft.change() as mine:
                    if into:
                        mine.rounds += pack.rounds
                    else:
                        draft.pack = pack
            except BaseException:
                if draft and not into:
                    self.drafts.delete(draft)
                raise
        if not into:
            draft.undo_stack.clear()
        s.draft = draft
        self.go(s, "node", ())
        s.note = f"✅ {'Добавил' if into else 'Открыл'}: раундов {len(pack.rounds)}, вопросов {pack.question_count}"

    async def got_siq(self, s: Session, message: Message, text: str) -> None:
        name = (message.document.file_name or "").lower() if message.document else ""
        if not name.endswith(".siq"):
            raise PackError("Нужен файл с расширением .siq.")
        target = self.data / "tmp" / f"{secrets.token_hex(8)}.siq"
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            await self.downloader.fetch(message, target)
            await self.open_siq(s, target)
        except TelegramAPIError as e:
            raise PackError("Телеграм не отдал файл, попробуй прислать ещё раз.") from e
        finally:
            target.unlink(missing_ok=True)

    async def got_text(self, s: Session, message: Message, text: str) -> None:
        if message.document:
            if (message.document.file_size or 0) > 5 * MB or not (message.document.file_name or "").lower().endswith(".txt"):
                raise PackError("Нужен файл .txt до 5 МБ.")
            target = self.data / "tmp" / secrets.token_hex(8)
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                await self.downloader.fetch(message, target)
                data = target.read_bytes()
            finally:
                target.unlink(missing_ok=True)
            try:
                text = data.decode("utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig")
            except UnicodeDecodeError:
                text = data.decode("cp1251", "replace")  # старый Блокнот
        if not text.strip():
            raise PackError("Здесь нужен текст или файл .txt.")
        s.ask.buffer = f"{s.ask.buffer}\n{text}"[-2_000_000:]

    async def got_logo(self, s: Session, message: Message, text: str) -> None:
        file, kind = attachment(message)
        if not file or kind != "image":
            raise PackError("Нужна картинка.")
        item = await self.receive(s, message, "image")
        if item.type != "image":
            raise PackError("Анимация на обложку не подойдёт, нужна обычная картинка.")
        with s.draft.change() as pack:
            pack.logo = item.value
        s.ask = None

    async def got_new(self, s: Session, ask: Ask, text: str) -> None:
        template = TEMPLATES.get(ask.arg, TEMPLATES["empty"])
        s.draft = self.drafts.create(s.user, s.name, make_rounds(*template), cut(" ".join(text.split()), 200))
        self.go(s, "node", ())
        if ask.arg == "text":
            s.ask = Ask("text")

    async def got_name(self, s: Session, ask: Ask, text: str) -> None:
        with s.draft.change():
            self.node(s.draft, ask.path).name = cut(" ".join(text.split()), 200)

    async def got_find(self, s: Session, ask: Ask, text: str) -> None:
        want, found = text.lower(), []
        for r, rnd in enumerate(s.draft.pack.rounds):
            for t, theme in enumerate(rnd.themes):
                if want in theme.name.lower():
                    found.append((dotted((r, t)), theme.name))
                for i, q in enumerate(theme.questions):
                    texts = [x.value for x in q.content + q.answer if x.type == "text"] + q.right + [q.comments]
                    texts += [q.option_text(label) for label, _ in q.options]
                    if hit := next((x for x in texts if want in x.lower()), None):
                        at = max(0, hit.lower().find(want) - 30)
                        found.append((dotted((r, t, i)), " ".join(hit[at:at + 120].split())))
        self.go(s, "list", (), "find")
        s.found = found

    async def got_answer(self, s: Session, ask: Ask, text: str) -> None:
        await self.put_answer(s, ask.path, text)

    async def got_option(self, s: Session, ask: Ask, text: str) -> None:
        rows = [re.sub(r"^(\+?)\s*[A-ZА-Я]\s*[.)]\s+", r"\1", x) for x in lines(text)]
        if not 2 <= len(rows) <= 26:
            raise PackError("Нужно от 2 до 26 вариантов, каждый с новой строки.")
        values = [x.lstrip("+").strip() for x in rows]
        if not all(values):
            raise PackError("Один из вариантов пустой.")
        with s.draft.change():
            q = self.node(s.draft, ask.path)
            q.answer_type = "select"
            q.options = [(LETTERS[i], [Item("text", v)]) for i, v in enumerate(values)]
            q.right = [LETTERS[i] for i, x in enumerate(rows) if x.startswith("+")][:1]
        if not q.right and s.filling is None:
            self.go(s, "options", ask.path)
        elif not q.right:
            s.note = "⚠️ Не вижу плюса у правильного варианта, пришли список ещё раз."

    async def got_price(self, s: Session, ask: Ask, text: str) -> None:
        with s.draft.change():
            self.node(s.draft, ask.path).price = number(text)

    async def got_prices(self, s: Session, ask: Ask, text: str) -> None:
        parts = text.split()
        if not 1 <= len(parts) <= 2:
            raise PackError("Нужны два числа через пробел: первая цена и шаг.")
        base, step = number(parts[0]), number(parts[-1])
        with s.draft.change():
            node = self.node(s.draft, ask.path)
            for theme in node.themes if len(ask.path) == 1 else [node]:
                for i, q in enumerate(theme.questions):
                    q.price = base + step * i

    async def got_time(self, s: Session, ask: Ask, text: str) -> None:
        with s.draft.change():
            self.node(s.draft, ask.path).duration = number(text, 0, 600) or None

    async def got_wrong(self, s: Session, ask: Ask, text: str) -> None:
        with s.draft.change():
            self.node(s.draft, ask.path).wrong = plaintext.split_answers(text)

    async def got_secret_theme(self, s: Session, ask: Ask, text: str) -> None:
        with s.draft.change():
            self.node(s.draft, ask.path).theme = cut(" ".join(text.split()), 200)

    async def got_secret_price(self, s: Session, ask: Ask, text: str) -> None:
        m = re.fullmatch(r"(\d{1,7})(?:\s*[-–—]\s*(\d{1,7})(?:\s*/\s*(\d{1,7}))?)?", text)
        low, high, step = (int(m[1]), int(m[2] or m[1]), int(m[3] or 0)) if m else (1, 0, 0)
        if high < low:
            raise PackError("Не понял цену. Например: 500, 200-1000 или 200-1000/200.")
        with s.draft.change():
            self.node(s.draft, ask.path).price_set = (low, high, step)

    async def got_deviation(self, s: Session, ask: Ask, text: str) -> None:
        if not re.fullmatch(r"\d{1,9}(?:[.,]\d{1,6})?", text):
            raise PackError("Нужно число, например 5 или 0.5.")
        with s.draft.change():
            self.node(s.draft, ask.path).deviation = float(text.replace(",", "."))

    async def got_seconds(self, s: Session, ask: Ask, text: str) -> None:
        part, index = ask.arg.split("~")
        with s.draft.change():
            self.items(s.draft, ask.path, part)[int(index)].duration = float(number(text, 0, 600)) or None

    async def got_edit_text(self, s: Session, ask: Ask, text: str) -> None:
        part, index = ask.arg.split("~")
        with s.draft.change():
            self.items(s.draft, ask.path, part)[int(index)].value = text

    async def got_trim(self, s: Session, ask: Ask, text: str) -> None:
        m = SPAN.fullmatch(text)
        if not m:
            raise PackError("Напиши начало и конец, например 0:15-0:40.")
        part, index = ask.arg.split("~")
        async with self.busy(s, "✂️ Обрезаю…"), self.heavy:
            new = await s.draft.trim(self.items(s.draft, ask.path, part)[int(index)], *seconds_span(m))
        with s.draft.change():
            self.items(s.draft, ask.path, part)[int(index)].value = new.value

    async def _info(self, s: Session, ask: Ask, key: str, value) -> None:
        with s.draft.change():
            setattr(self.node(s.draft, ask.path).info, key, value)

    async def got_comment(self, s: Session, ask: Ask, text: str) -> None:
        await self._info(s, ask, "comments", text)

    async def got_showman(self, s: Session, ask: Ask, text: str) -> None:
        await self._info(s, ask, "showman", text)

    async def got_sources(self, s: Session, ask: Ask, text: str) -> None:
        await self._info(s, ask, "sources", lines(text))

    async def got_authors(self, s: Session, ask: Ask, text: str) -> None:
        await self._info(s, ask, "authors", lines(text))

    async def got_tags(self, s: Session, ask: Ask, text: str) -> None:
        with s.draft.change() as pack:
            pack.tags = list(dict.fromkeys(x.strip() for x in re.split(r"[,\n]", text) if x.strip()))[:30]


def cut_html(text: str, short: str) -> str:
    """Длинный экран нельзя резать посреди тега — показываем короткий вариант."""
    return text if size(text) < 3900 else short


def seconds_span(m: re.Match) -> tuple[float, float]:
    def at(minutes: str | None, sec: str) -> float:
        return int((minutes or "0:")[:-1]) * 60 + float(sec.replace(",", "."))
    start, end = at(m[1], m[2]), at(m[3], m[4])
    if end <= start:
        raise PackError("Конец куска должен быть позже начала.")
    return start, end


def photo_bytes(path: Path) -> tuple[bool, bytes]:
    """Картинка в том виде, в каком её примет Телеграм. (False, …) — это анимация."""
    with tempfile.TemporaryDirectory() as folder:
        out = Path(folder) / "photo.jpg"
        return (True, out.read_bytes()) if _image(path, out) else (False, b"")


def clean(folder: Path) -> None:
    shutil.rmtree(folder, ignore_errors=True)
