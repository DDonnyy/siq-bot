"""Черновики паков: хранение, отмена, шаблоны, медиа, проверка и сборка .siq."""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import hashlib
import json
import re
import secrets
import shutil
import time
import uuid
import zipfile
from pathlib import Path
from urllib.parse import quote

from PIL import Image

from . import grid
from .library import _image, _probe, _run, encode_video
from .pack import Archive, Info, Item, Pack, PackError, Question, Round, Theme, parse_xml
from .writer import to_xml

FOLDERS = {"image": "Images", "audio": "Audio", "video": "Video", "html": "Html"}
MB = 1024 * 1024
# Требования «контроля качества» SIQuester
SIZE_MB = {"image": 1, "audio": 5, "video": 10, "html": 10}
EXTENSIONS = {"image": {".jpg", ".jpe", ".jpeg", ".png", ".gif", ".webp", ".avif"}, "audio": {".mp3", ".opus"},
              "video": {".mp4"}, "html": {".html"}}
SERVER_MB = 100  # GameServerFileSizeLimitMB в SIQuester
MAX_DRAFTS, MAX_DRAFT_MB = 30, 500
UNDO = 50
TAGS = ["Общие знания", "Аниме", "Игры", "История", "Кино", "Книги", "Мемы", "Музыка", "Мультфильмы", "Наука",
        "География", "Искусство", "Спорт", "Сериалы", "ТВ", "Юмор", "Смешанная (солянка)"]
# (раундов, тем, вопросов, базовая цена, тем в финале) — «классика» как в SIQuester
TEMPLATES = {"classic": (3, 6, 5, 100, 7), "short": (2, 4, 5, 100, 3), "mini": (1, 3, 5, 100, 0), "empty": (0, 0, 0, 100, 0)}


def make_rounds(rounds: int, themes: int, questions: int, price: int, final: int) -> list[Round]:
    out = [Round(f"Раунд {r}", themes=[Theme("", [Question(price * r * k) for k in range(1, questions + 1)])
                                       for _ in range(themes)]) for r in range(1, rounds + 1)]
    if final:
        out.append(Round("Финал", True, [Theme("", [Question(0)]) for _ in range(final)]))
    return out


def next_price(rnd: Round, theme: Theme, index: int) -> int:
    """Цена следующего вопроса — правило из SIQuester."""
    prices = [q.price for q in theme.questions]
    if len(prices) > 1:
        return max(0, prices[-1] + prices[1] - prices[0])
    if prices:
        return prices[0] * 2
    return 0 if rnd.final else 100 * (index + 1)


def append_item(items: list[Item], new: Item) -> None:
    """Картинки и текст показываются вместе со звуком или видео, а два звука — по очереди."""
    timed = ("audio", "video")
    start = next((i + 1 for i in range(len(items) - 2, -1, -1) if items[i].wait), 0)
    if items:
        items[-1].wait = new.type in timed and any(x.type in timed for x in items[start:])
    items.append(new)


class Draft:
    def __init__(self, folder: Path):
        self.folder, self.id = folder, folder.name
        meta = json.loads((folder / "draft.json").read_text("utf-8"))
        self.owner: int = meta["owner"]
        self.pack: Pack = parse_xml((folder / "content.xml").read_bytes())
        self.rev = secrets.randbelow(10_000)  # кнопки с чужой ревизией считаются устаревшими
        self.undo_stack: list[bytes] = []
        self.published: str = meta.get("published", "")  # id в библиотеке бота

    @property
    def updated(self) -> float:
        return (self.folder / "content.xml").stat().st_mtime

    def set_published(self, pack_id: str) -> None:
        self.published = pack_id
        path = self.folder / "draft.json"
        path.write_text(json.dumps(json.loads(path.read_text("utf-8")) | {"published": pack_id}), "utf-8")

    def _write(self, data: bytes) -> None:
        tmp = self.folder / "content.tmp"
        tmp.write_bytes(data)
        tmp.replace(self.folder / "content.xml")
        self.rev = (self.rev + 1) % 10_000

    @contextlib.contextmanager
    def change(self):
        """Всё изменение целиком: либо сохранилось и попало в «Отменить», либо откатилось."""
        before = to_xml(self.pack)
        try:
            yield self.pack
            after = to_xml(self.pack)
        except BaseException:
            self.pack = parse_xml(before)
            raise
        if after != before:
            self.undo_stack = [*self.undo_stack, before][-UNDO:]
            self._write(after)

    def undo(self) -> bool:
        if not self.undo_stack:
            return False
        data = self.undo_stack.pop()
        self.pack = parse_xml(data)
        self._write(data)
        return True

    # --- медиа -------------------------------------------------------------------

    def media_path(self, item: Item) -> Path:
        return self.folder / FOLDERS[item.type] / Path(item.value).name

    def media_size(self) -> int:
        return sum(p.stat().st_size for f in FOLDERS.values() for p in (self.folder / f).glob("*"))

    def _store(self, src: Path, kind: str, suffix: str) -> Item:
        """Имя файла — хеш: по нему нельзя угадать ответ, а повторы не занимают место."""
        with src.open("rb") as f:
            name = hashlib.file_digest(f, "sha256").hexdigest()[:20] + suffix
        target = self.folder / FOLDERS[kind] / name
        target.parent.mkdir(exist_ok=True)
        if not target.exists():
            shutil.move(src, target)
        return Item(kind, name, is_ref=True, placement="background" if kind == "audio" else "")

    async def add_media(self, src: Path, kind: str, cut: tuple[float, float] | None = None) -> Item:
        """Сжимает файл под требования SIGame и кладёт в черновик."""
        if self.media_size() > MAX_DRAFT_MB * MB:
            raise PackError(f"В черновике уже больше {MAX_DRAFT_MB} МБ медиа — это предел.")
        if cut and cut[0] >= (length := (await self._length(src))):
            raise PackError(f"В записи всего {length:.0f} с, такого куска в ней нет.")
        work = self.folder / "work" / secrets.token_hex(6)
        work.mkdir(parents=True)
        span = ["-ss", f"{cut[0]:.3f}", "-t", f"{cut[1] - cut[0]:.3f}"] if cut else []
        limit = SIZE_MB[kind] * MB
        try:
            if kind == "image":
                out = work / "o.jpg"
                if await asyncio.to_thread(_image, src, out) is None:
                    kind = "video"  # анимация
                else:
                    await asyncio.to_thread(_shrink, out, limit)
                    return self._store(out, "image", ".jpg")
            if kind == "audio":
                out = work / "o.mp3"
                for rate in ("160k", "96k", "56k"):
                    await _run("ffmpeg", "-v", "error", "-y", "-protocol_whitelist", "file", *span, "-i", str(src),
                               "-map", "0:a:0", "-map_metadata", "-1", "-c:a", "libmp3lame", "-b:a", rate, str(out))
                    if out.stat().st_size <= limit:
                        break
                else:
                    raise PackError("Запись слишком длинная. Обрежь её до нужного куска и пришли ещё раз.")
                return self._store(out, "audio", ".mp3")
            out = work / "o.mp4"
            await encode_video(src, out, True, SIZE_MB["video"] * MB, span)
            return self._store(out, "video", ".mp4")
        except PackError:
            raise
        except FileNotFoundError as e:
            raise PackError("На компьютере с ботом не установлен ffmpeg.") from e
        except Exception as e:
            raise PackError("Не получилось обработать файл: он повреждён, слишком длинный или в редком формате.") from e
        finally:
            shutil.rmtree(work, ignore_errors=True)

    async def trim(self, item: Item, start: float, end: float) -> Item:
        return await self.add_media(self.media_path(item), item.type, (start, end))

    @staticmethod
    async def _length(path: Path) -> float:
        try:
            return (await _probe(path))[0]
        except (RuntimeError, OSError) as e:
            raise PackError("Не получилось прочитать запись.") from e

    # --- импорт ------------------------------------------------------------------

    def read_siq(self, path: Path) -> Pack:
        """Разбирает чужой .siq и перекладывает его медиа к себе. Вызывать в потоке."""
        with Archive(path, playable=False) as archive:
            pack, names = archive.pack, {}
            logo = Item("image", pack.logo, is_ref=True)
            work = self.folder / "work"
            work.mkdir(exist_ok=True)
            for item in [logo, *pack.items()] if pack.logo else list(pack.items()):
                if not item.is_ref or item.type not in FOLDERS:
                    continue
                entry = archive.find(item)
                if entry is None:
                    continue  # останется ссылкой в никуда — об этом скажет проверка
                if entry not in names:
                    tmp = work / secrets.token_hex(6)
                    with archive.zip.open(entry) as src, tmp.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
                    names[entry] = self._store(tmp, item.type, Path(entry).suffix.lower()[:8]).value
                    tmp.unlink(missing_ok=True)
                item.value = names[entry]
            pack.logo = logo.value
        return pack

    # --- проверка ----------------------------------------------------------------

    def problems(self) -> list[tuple[str, str]]:
        """[(путь, что не так)] — проверки из SIQuester."""
        out: list[tuple[str, str]] = []
        if not self.pack.rounds:
            out.append(("", "в паке нет раундов"))
        if self.pack.logo and not self.media_path(Item("image", self.pack.logo)).exists():
            out.append(("", "пропал файл логотипа"))
        for r, rnd in enumerate(self.pack.rounds):
            if not rnd.themes:
                out.append((f"{r}", "в раунде нет тем"))
            for t, theme in enumerate(rnd.themes):
                if not theme.name:
                    out.append((f"{r}.{t}", "у темы нет названия"))
                if not theme.questions:
                    out.append((f"{r}.{t}", "в теме нет вопросов"))
                if rnd.final and len(theme.questions) > 1:
                    out.append((f"{r}.{t}", "в финале играется только первый вопрос темы"))
                for i, q in enumerate(theme.questions):
                    out += [(f"{r}.{t}.{i}", text) for text in self.question_problems(q)]
        size = self.media_size_used() / MB
        if size > SERVER_MB:
            out.append(("", f"медиа весит {size:.0f} МБ, сервер SIGame берёт паки до {SERVER_MB} МБ"))
        return out

    def question_problems(self, q: Question) -> list[str]:
        out = []
        if q.type != "secretNoQuestion":
            if not q.content and not q.right:
                return ["вопрос не заполнен"]
            if not q.content:
                out.append("нет вопроса")
            if not q.right:
                out.append("нет правильного ответа")
        if q.type in ("secret", "secretPublicPrice") and not q.theme:
            out.append("у кота в мешке не задана тема")
        if q.answer_type == "select":
            if len(q.options) < 2:
                out.append("нужно хотя бы два варианта ответа")
            elif any(not items for _, items in q.options):
                out.append("есть пустой вариант ответа")
            elif q.right and not set(q.right) <= {label for label, _ in q.options}:
                out.append("правильный вариант не совпадает ни с одной буквой")
        if q.answer_type == "point" and (q.image() is None or q.right and q.point() is None):
            out.append("для точки на картинке нужны картинка и сама точка")
        if q.answer_type == "number" and q.right and not re.fullmatch(r"[-+]?\d+(?:[.,]\d+)?", q.right[0]):
            out.append("правильный ответ должен быть числом")
        texts = [i.value for i in q.content if i.type == "text"] + q.right[:1] + q.info.sources[:1] + [q.comments]
        if any(not brackets_ok(t) for t in texts):
            out.append("не сходятся скобки")
        for item in [*q.content, *q.answer, *(i for _, items in q.options for i in items)]:
            if item.type != "text":
                out += self.item_problems(item)
        return out

    def item_problems(self, item: Item) -> list[str]:
        if not item.is_ref:
            return ["ссылка на внешний файл: в игре он может не открыться"]
        path, out = self.media_path(item), []
        if not path.exists():
            return ["пропал медиафайл"]
        if (size := path.stat().st_size) > SIZE_MB[item.type] * MB:
            out.append(f"файл {size / MB:.1f} МБ, а рекомендуется до {SIZE_MB[item.type]} МБ")
        if path.suffix.lower() not in EXTENSIONS[item.type]:
            out.append(f"формат {path.suffix or 'без расширения'} SIGame не рекомендует")
        return out

    def used_files(self) -> dict[str, Path]:
        """{«Images/имя»: путь} — только то, на что есть ссылки."""
        items = [i for i in self.pack.items() if i.is_ref and i.type in FOLDERS]
        if self.pack.logo:
            items.append(Item("image", self.pack.logo, is_ref=True))
        return {f"{FOLDERS[i.type]}/{Path(i.value).name}": p for i in items if (p := self.media_path(i)).exists()}

    def media_size_used(self) -> int:
        return sum(p.stat().st_size for p in self.used_files().values())

    # --- сборка ------------------------------------------------------------------

    def build(self, target: Path) -> Path:
        """Собирает .siq в точности как SIQuester. Вызывать в потоке."""
        files, hashes = self.used_files(), {}
        for name, path in files.items():
            with path.open("rb") as f:
                hashes[name] = hashlib.file_digest(f, "sha256").hexdigest().upper()
        quality = all(p.stat().st_size <= SIZE_MB[k] * MB and p.suffix.lower() in EXTENSIONS[k]
                      for n, p in files.items() for k, f in FOLDERS.items() if n.startswith(f)) \
            and all(i.is_ref or i.type == "text" for i in self.pack.items())
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".part")
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            # Дата постоянная: тот же пак даёт тот же файл, и бот не готовит его заново.
            z.writestr(zipfile.ZipInfo("content.xml"), to_xml(self.pack, hashes), zipfile.ZIP_DEFLATED)
            if quality:
                z.writestr(zipfile.ZipInfo("quality.marker"), b"")
            for name, path in files.items():
                folder, file = name.split("/", 1)
                z.write(path, f"{folder}/{quote(file)}", zipfile.ZIP_STORED)
        tmp.replace(target)
        return target

    def file_name(self) -> str:
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", self.pack.name)
        return (" ".join(name.split()).strip(". ")[:80] or "pack") + ".siq"


def _shrink(path: Path, limit: int) -> None:
    side, quality = 2560, 88
    while path.stat().st_size > limit and side > 400:
        with Image.open(path) as im:
            im = im.convert("RGB")
        im.thumbnail((side, side), Image.LANCZOS)
        im.save(path, "JPEG", quality=quality)
        side, quality = int(side * 0.8), max(70, quality - 6)


def brackets_ok(text: str) -> bool:
    depth = 0
    for ch in text:
        depth += (ch == "(") - (ch == ")")
        if depth < 0:
            return False
    return depth == 0


def set_point(draft: Draft, q: Question, x: float, y: float) -> None:
    with Image.open(draft.media_path(q.image())) as im:
        aspect = im.width / im.height
    q.right = [f"{min(1, max(0, x)):.3f},{min(1, max(0, y)):.3f},{aspect:.2f}"]
    q.deviation = q.deviation or 0.08


def cell_center(draft: Draft, q: Question, text: str) -> tuple[float, float] | None:
    """«Д7» или «0.35, 0.6» → точка."""
    if m := re.fullmatch(r"\s*(0?[.,]\d+|[01])\s*[;,\s]\s*(0?[.,]\d+|[01])\s*", text):
        return float(m[1].replace(",", ".")), float(m[2].replace(",", "."))
    with Image.open(draft.media_path(q.image())) as im:
        cols, rows = grid.shape(*im.size)
    cell = grid.parse_cell(text, cols, rows)
    return ((cell[0] + .5) / cols, (cell[1] + .5) / rows) if cell else None


class Drafts:
    def __init__(self, data: Path):
        self.root = data / "drafts"
        self.root.mkdir(parents=True, exist_ok=True)
        self.all: dict[str, Draft] = {}
        for folder in self.root.iterdir():
            if (folder / "draft.json").exists() and (folder / "content.xml").exists():
                try:
                    draft = self.all[folder.name] = Draft(folder)
                    used = set(draft.used_files().values())  # отменять после запуска нечего
                    for file in [p for f in FOLDERS.values() for p in (folder / f).glob("*") if p not in used]:
                        file.unlink()
                except (PackError, ValueError, KeyError, OSError):
                    continue
                shutil.rmtree(folder / "work", ignore_errors=True)

    def of(self, user: int) -> list[Draft]:
        return sorted((d for d in self.all.values() if d.owner == user), key=lambda d: -d.updated)

    def create(self, user: int, author: str, rounds: list[Round], name: str = "Новый пак") -> Draft:
        if len(self.of(user)) >= MAX_DRAFTS:
            raise PackError(f"У тебя уже {MAX_DRAFTS} черновиков. Удали ненужные.")
        folder = self.root / secrets.token_hex(4)
        folder.mkdir()
        pack = Pack(name, rounds, Info([author]), id=str(uuid.uuid4()), date=dt.date.today().strftime("%d.%m.%Y"),
                    language="ru-RU", difficulty=5)
        (folder / "content.xml").write_bytes(to_xml(pack))
        (folder / "draft.json").write_text(json.dumps({"owner": user, "created": time.time()}), "utf-8")
        draft = self.all[folder.name] = Draft(folder)
        return draft

    def delete(self, draft: Draft) -> None:
        self.all.pop(draft.id, None)
        shutil.rmtree(draft.folder, ignore_errors=True)
