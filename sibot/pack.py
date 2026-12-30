"""Чтение .siq (версии 4 и 5): zip с content.xml и папками Images/Audio/Video."""
from __future__ import annotations

import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

MAX_XML = 50 * 1024 * 1024
MAX_UNPACKED = 2 * 1024 * 1024 * 1024
FOLDERS = {"image": "images", "audio": "audio", "video": "video", "html": "html"}


class PackError(Exception):
    """Пак не читается; текст показывается пользователю."""


@dataclass
class Item:
    type: str  # text | image | audio | video | html
    value: str
    is_ref: bool = False
    wait: bool = True  # следующий элемент ждёт окончания этого
    duration: float | None = None
    placement: str = ""  # screen | replic | background; пусто — как принято для типа


@dataclass
class Info:
    """Авторы, источники и комментарий — есть у пака, раунда, темы и вопроса."""
    authors: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    comments: str = ""
    showman: str = ""  # комментарий только для ведущего


@dataclass
class Question:
    price: int
    type: str = ""  # "" — тип по умолчанию для раунда
    content: list[Item] = field(default_factory=list)
    answer: list[Item] = field(default_factory=list)
    right: list[str] = field(default_factory=list)
    wrong: list[str] = field(default_factory=list)
    answer_type: str = "text"  # text | number | select | point
    options: list[tuple[str, list[Item]]] = field(default_factory=list)
    deviation: float = 0.0
    duration: int | None = None
    theme: str = ""  # для «кота в мешке»
    price_set: tuple[int, int, int] | None = None  # min, max, step
    selection_mode: str = "exceptCurrent"
    info: Info = field(default_factory=Info)

    @property
    def comments(self) -> str:
        return self.info.comments

    @property
    def filled(self) -> bool:
        return self.type == "secretNoQuestion" or bool(self.content and self.right)

    def option_text(self, label: str) -> str:
        for name, items in self.options:
            if name == label:
                return " ".join(i.value.strip() for i in items if i.type == "text")
        return ""

    def right_text(self) -> str:
        if self.answer_type == "select":
            return "; ".join(f"{r} — {self.option_text(r)}".rstrip(" —") for r in self.right)
        if self.answer_type == "point":
            return "отмечено на картинке"
        return " / ".join(self.right)

    def point(self) -> tuple[float, float] | None:
        try:
            x, y = (float(v) for v in self.right[0].split(",")[:2])
        except (IndexError, ValueError):
            return None
        return (x, y) if 0 <= x <= 1 and 0 <= y <= 1 else None

    def image(self) -> Item | None:
        return next((i for i in self.content if i.type == "image" and i.is_ref), None)


@dataclass
class Theme:
    name: str
    questions: list[Question] = field(default_factory=list)
    info: Info = field(default_factory=Info)

    @property
    def comments(self) -> str:
        return self.info.comments


@dataclass
class Round:
    name: str
    final: bool = False
    themes: list[Theme] = field(default_factory=list)
    info: Info = field(default_factory=Info)

    @property
    def comments(self) -> str:
        return self.info.comments


@dataclass
class Pack:
    name: str
    rounds: list[Round] = field(default_factory=list)
    info: Info = field(default_factory=Info)
    id: str = ""
    date: str = ""
    publisher: str = ""
    difficulty: int = 0
    restriction: str = ""
    language: str = ""
    logo: str = ""  # имя файла из Images
    tags: list[str] = field(default_factory=list)

    @property
    def authors(self) -> list[str]:
        return self.info.authors

    @property
    def question_count(self) -> int:
        return sum(len(t.questions) for r in self.rounds for t in r.themes)

    def items(self):
        for rnd in self.rounds:
            for theme in rnd.themes:
                for q in theme.questions:
                    yield from q.content
                    yield from q.answer
                    for _, items in q.options:
                        yield from items


# --- XML -----------------------------------------------------------------

def _tag(el: ET.Element) -> str:
    return el.tag.rsplit("}", 1)[-1]


def _kids(el: ET.Element | None, name: str) -> list[ET.Element]:
    return [] if el is None else [c for c in el if _tag(c) == name]


def _kid(el: ET.Element | None, name: str) -> ET.Element | None:
    found = _kids(el, name)
    return found[0] if found else None


def _texts(parent: ET.Element | None, name: str) -> list[str]:
    return [e.text.strip() for e in _kids(parent, name) if e.text and e.text.strip()]


def _info(el: ET.Element) -> Info:
    info = _kid(el, "info")
    return Info(_texts(_kid(info, "authors"), "author"), _texts(_kid(info, "sources"), "source"),
                "\n".join(_texts(info, "comments")), "\n".join(_texts(info, "showmanComments")))


def _int(text: str | None, default: int = 0) -> int:
    try:
        return int(float((text or "").strip()))
    except (ValueError, OverflowError):
        return default


def _float(text: str | None) -> float:
    try:
        return float((text or "0").strip().replace(",", "."))
    except ValueError:
        return 0.0


def _timespan(text: str | None) -> float | None:
    """«00:00:05», «5» → секунды."""
    if not text:
        return None
    try:
        total = 0.0
        for part in text.split(":"):
            total = total * 60 + float(part)
        return total or None
    except ValueError:
        return None


def _content(param: ET.Element | None) -> list[Item]:
    out = []
    for el in _kids(param, "item"):
        value = el.text or ""
        kind = el.get("type", "text")
        if not value.strip():
            continue
        out.append(Item(
            type=kind if kind in FOLDERS else "text",
            value=value if kind == "text" else value.strip(),
            is_ref=el.get("isRef", "").lower() == "true",
            wait=el.get("waitForFinish", "").lower() != "false",
            duration=_timespan(el.get("duration")),
            placement=el.get("placement", ""),
        ))
    return out


def _number_set(text: str) -> tuple[int, int, int] | None:
    text = (text or "").strip()
    if re.fullmatch(r"\d+", text):
        return int(text), int(text), 0
    m = re.fullmatch(r"\[(\d+);(\d+)\](?:/(\d+))?", text)
    return (int(m[1]), int(m[2]), int(m[3] or 0)) if m else None


ALIASES = {
    "simple": "", "withButton": "", "forYourself": "noRisk",
    "auction": "stake", "sponsored": "noRisk", "cat": "secret", "bagcat": "secret",
}


def _question(el: ET.Element) -> Question | None:
    price = _int(el.get("price"))
    if price < 0:  # пустая клетка табло
        return None
    q = Question(price=price, info=_info(el))
    q.right = _texts(_kid(el, "right"), "answer")
    q.wrong = _texts(_kid(el, "wrong"), "answer")

    params = {p.get("name", ""): p for p in _kids(_kid(el, "params"), "param")}
    scenario = _kid(el, "scenario")
    if scenario is not None:
        _read_v4(q, el, scenario)
    else:
        kind = el.get("type", "")
        q.type = ALIASES.get(kind, kind)
        q.content = _content(params.get("question"))
        q.answer = _content(params.get("answer"))

        def text(name: str) -> str:
            return (params[name].text or "").strip() if name in params else ""

        q.answer_type = text("answerType") or "text"
        q.options = [(p.get("name", ""), _content(p)) for p in _kids(params.get("answerOptions"), "param")]
        q.deviation = _float(text("answerDeviation"))
        q.duration = _int(text("answerDuration")) or None
        q.theme = text("theme")
        q.selection_mode = text("selectionMode") or "exceptCurrent"
        number_set = _kid(params.get("price"), "numberSet")
        if number_set is not None:
            q.price_set = tuple(_int(number_set.get(k)) for k in ("minimum", "maximum", "step"))
        else:
            q.price_set = _number_set(text("price"))
    if q.answer_type not in ("text", "number", "select", "point"):
        q.answer_type = "text"
    return q


def _read_v4(q: Question, el: ET.Element, scenario: ET.Element) -> None:
    kind_el = _kid(el, "type")
    kind = kind_el.get("name", "") if kind_el is not None else ""
    params = {p.get("name", ""): (p.text or "").strip() for p in _kids(kind_el, "param")}
    q.type = ALIASES.get(kind, kind)
    if q.type == "secret":
        q.theme = params.get("theme", "")
        q.price_set = _number_set(params.get("cost", ""))
        q.selection_mode = "any" if params.get("self") == "true" else "exceptCurrent"
        q.type = {"never": "secretNoQuestion", "before": "secretPublicPrice"}.get(params.get("knows", ""), "secret")
    target = q.content
    for atom in _kids(scenario, "atom"):
        kind = atom.get("type", "text")
        if kind == "marker":
            target = q.answer
            continue
        value = atom.text or ""
        if not value.strip():
            continue
        placement = "replic" if kind == "say" else ""
        kind = {"voice": "audio", "say": "text"}.get(kind, kind)
        is_ref = kind in FOLDERS and value.startswith("@")
        seconds = _float(atom.get("time"))
        target.append(Item(
            type=kind if kind in FOLDERS else "text",
            value=value[1:] if is_ref else value,
            is_ref=is_ref,
            wait=seconds > 0 or kind in ("audio", "video"),
            duration=seconds if seconds > 0 else None,
            placement=placement,
        ))


def parse_xml(data: bytes) -> Pack:
    if b"<!DOCTYPE" in data[:4096] or b"<!ENTITY" in data:
        raise PackError("В content.xml есть DTD — такие паки не поддерживаются.")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise PackError(f"content.xml повреждён: {e}") from e
    if _tag(root) != "package":
        raise PackError("content.xml не похож на пакет «Своей игры».")
    pack = Pack(
        name=(root.get("name") or "Без названия").strip(), info=_info(root), id=root.get("id", ""),
        date=root.get("date", ""), publisher=root.get("publisher", ""), difficulty=_int(root.get("difficulty")),
        restriction=root.get("restriction", ""), language=root.get("language", ""),
        logo=root.get("logo", "").removeprefix("@"), tags=_texts(_kid(root, "tags"), "tag"))
    for r in _kids(_kid(root, "rounds"), "round"):
        rnd = Round(name=(r.get("name") or "").strip(), final=r.get("type", "") in ("final", "themeList"), info=_info(r))
        for t in _kids(_kid(r, "themes"), "theme"):
            questions = [q for q in map(_question, _kids(_kid(t, "questions"), "question")) if q]
            rnd.themes.append(Theme((t.get("name") or "").strip(), questions, _info(t)))
        pack.rounds.append(rnd)
    return pack


def make_playable(pack: Pack) -> None:
    """Убирает пустоты и чинит то, что нельзя сыграть как задумано."""
    for i, rnd in enumerate(pack.rounds, 1):
        rnd.name = rnd.name or ("Финал" if rnd.final else f"Раунд {i}")
        for n, theme in enumerate(rnd.themes, 1):
            theme.name = theme.name or f"Тема {n}"
            theme.questions = [q for q in theme.questions if q.content or q.right or q.type == "secretNoQuestion"]
            for q in theme.questions:
                # Неполные автоматические типы становятся обычным текстом — судит ведущий.
                if q.answer_type == "select" and not (q.options and q.right) \
                        or q.answer_type == "point" and (q.point() is None or q.image() is None):
                    q.answer_type = "text"
        rnd.themes = [t for t in rnd.themes if t.questions]
    pack.rounds = [r for r in pack.rounds if r.themes]
    if not pack.rounds:
        raise PackError("В паке нет ни одного вопроса.")


# --- zip -----------------------------------------------------------------

def _norm(name: str) -> str:
    return unicodedata.normalize("NFC", unquote(name).replace("\\", "/")).lower()


class Archive:
    """Открытый .siq: разобранный пак и доступ к медиафайлам."""

    def __init__(self, path: Path, playable: bool = True):
        try:
            self.zip = zipfile.ZipFile(path)
        except (zipfile.BadZipFile, OSError) as e:
            raise PackError("Файл не открывается как .siq (это должен быть zip-архив).") from e
        infos = [i for i in self.zip.infolist() if not i.is_dir()]
        if sum(i.file_size for i in infos) > MAX_UNPACKED:
            raise PackError("Пак слишком большой в распакованном виде.")
        self.entries = {_norm(i.filename): i for i in infos}
        content = self.entries.get("content.xml")
        if content is None:
            raise PackError("В архиве нет content.xml — это не пак «Своей игры».")
        if content.file_size > MAX_XML:
            raise PackError("content.xml слишком большой.")
        self.pack = parse_xml(self.zip.read(content))
        if playable:
            make_playable(self.pack)

    def find(self, item: Item) -> str | None:
        """Имя записи в архиве для элемента-ссылки."""
        name = _norm(item.value)
        folders = [FOLDERS.get(item.type, "")] + list(FOLDERS.values())
        for folder in folders:
            if f"{folder}/{name}" in self.entries:
                return self.entries[f"{folder}/{name}"].filename
        return self.entries[name].filename if name in self.entries else None

    def close(self) -> None:
        self.zip.close()

    def __enter__(self) -> "Archive":
        return self

    def __exit__(self, *_) -> None:
        self.close()
