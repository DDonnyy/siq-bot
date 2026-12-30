"""Картинки в стиле «Своей игры»: синее табло, золотые цены, вопрос на экране.

Каждая функция возвращает JPEG или None, если красиво нарисовать не выйдет
(слишком длинный текст, буквы, которых нет в шрифте) — тогда бот шлёт карточку.
"""
from __future__ import annotations

import re
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .grid import _font as _load_font

WIDTH, PAD, GAP = 1280, 28, 6
TOP, BOTTOM = (24, 44, 178), (6, 10, 74)  # фон
CELL_TOP, CELL_BOTTOM = (32, 62, 214), (16, 32, 146)  # клетка
EMPTY, EDGE = (10, 18, 96), (3, 6, 44)
GOLD, WHITE, RED = (255, 204, 64), (255, 255, 255), (255, 120, 110)
EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u231A-\u23FF]")
_JOINED = re.compile("\u200d.|[\ufe0e\ufe0f\U0001F3FB-\U0001F3FF]")
_font = lru_cache(maxsize=None)(_load_font)


@lru_cache(maxsize=1)
def _emoji_font() -> ImageFont.FreeTypeFont | None:
    for name in ("seguiemj.ttf", "NotoColorEmoji.ttf", "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
                 "/System/Library/Fonts/Apple Color Emoji.ttc"):
        for size in (109, 160):  # у растровых шрифтов только один размер
            try:
                return ImageFont.truetype(name, size)
            except OSError:
                continue
    return None


@lru_cache(maxsize=512)
def _emoji(char: str, size: int) -> Image.Image | None:
    font = _emoji_font()
    if font is None:
        return None
    im = Image.new("RGBA", (font.size * 2, font.size * 2), (0, 0, 0, 0))
    ImageDraw.Draw(im).text((font.size // 2, font.size // 2), char, font=font, embedded_color=True, fill="white")
    box = im.getbbox()
    if not box:
        return None
    im = im.crop(box)
    k = size / max(im.size)
    return im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))), Image.LANCZOS)


@lru_cache(maxsize=4096)
def _known(char: str) -> bool:
    font = _font(40)
    mask, missing = font.getmask(char), font.getmask("\uffff")
    return (mask.size, bytes(mask)) != (missing.size, bytes(missing))


def _clean(text: str) -> str:
    return _JOINED.sub("", text).strip()


def _drawable(*texts: str) -> bool:
    return all(c.isspace() or EMOJI.match(c) or _known(c) for t in texts for c in _clean(t))


def _runs(text: str) -> list[tuple[bool, str]]:
    return [(bool(EMOJI.match(part)), part) for part in re.split(f"({EMOJI.pattern})", text) if part]


def _width(text: str, size: int) -> float:
    total = 0.0
    for emoji, part in _runs(text):
        if emoji:
            total += size * 1.12 if _emoji(part, size) else 0
        else:
            total += _font(size).getlength(part)
    return total


def _write(im: Image.Image, x: float, y: float, text: str, size: int, fill, align: str = "left") -> None:
    """Строка с центром по высоте в y; тень — чтобы текст «светился» на синем."""
    x -= {"left": 0, "center": _width(text, size) / 2, "right": _width(text, size)}[align]
    draw, shade = ImageDraw.Draw(im), max(2, size // 18)
    for emoji, part in _runs(text):
        if emoji:
            if glyph := _emoji(part, size):
                im.paste(glyph, (round(x + size * .06), round(y - glyph.height / 2)), glyph)
                x += size * 1.12
            continue
        draw.text((x + shade, y + shade), part, font=_font(size), fill=EDGE, anchor="lm")
        draw.text((x, y), part, font=_font(size), fill=fill, anchor="lm")
        x += _font(size).getlength(part)


def _wrap(text: str, size: int, width: float) -> list[str] | None:
    lines = []
    for paragraph in text.split("\n"):
        line = ""
        for word in paragraph.split():
            longer = f"{line} {word}".strip()
            if line and _width(longer, size) > width:
                lines.append(line)
                longer = word
            if _width(longer, size) > width:
                return None  # даже одно слово не влезло
            line = longer
        lines.append(line)
    return lines


def _fit(text: str, width: float, height: float, largest: int, smallest: int) -> tuple[int, list[str]] | None:
    """Самый крупный кегль, при котором текст помещается."""
    for size in range(largest, smallest - 1, -2):
        lines = _wrap(text, size, width)
        if lines and len(lines) * size * 1.22 <= height:
            return size, lines
    return None


def _gradient(size: tuple[int, int], top, bottom) -> Image.Image:
    mask = Image.linear_gradient("L").resize(size)
    return Image.composite(Image.new("RGB", size, bottom), Image.new("RGB", size, top), mask)


def _cell(im: Image.Image, box: tuple[int, int, int, int], lit: bool = True) -> None:
    x0, y0, x1, y1 = box
    size = (x1 - x0, y1 - y0)
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), 10, fill=255)
    im.paste(_gradient(size, CELL_TOP, CELL_BOTTOM) if lit else Image.new("RGB", size, EMPTY), (x0, y0), mask)


def _block(im: Image.Image, box, text: str, largest: int, smallest: int, fill, align: str = "center") -> bool:
    """Текст по центру клетки, с переносами. False — не поместился."""
    x0, y0, x1, y1 = box
    fitted = _fit(_clean(text), x1 - x0 - 36, y1 - y0 - 12, largest, smallest)
    if not fitted:
        return False
    size, lines = fitted
    y = (y0 + y1) / 2 - (len(lines) - 1) * size * 1.22 / 2
    for i, line in enumerate(lines):
        _write(im, x0 + 18 if align == "left" else (x0 + x1) / 2, y + i * size * 1.22, line, size, fill, align)
    return True


def _screen(height: int) -> Image.Image:
    return _gradient((WIDTH, height), TOP, BOTTOM)


def _jpeg(im: Image.Image) -> bytes:
    buf = BytesIO()
    im.save(buf, "JPEG", quality=90)
    return buf.getvalue()


def num(value: int) -> str:
    return f"{value:,}".replace(",", " ").replace("-", "−")


def board(themes: list[tuple[str, list[int | None]]]) -> bytes | None:
    """Табло раунда. [(тема, [цена или None, если сыграно])]."""
    columns = max((len(p) for _, p in themes), default=0)
    if not 1 <= columns <= 10 or len(themes) > 14 or not _drawable(*(t for t, _ in themes)):
        return None
    row = 108 if len(themes) <= 8 else 84
    left = 470 if columns <= 6 else 360
    step = (WIDTH - 2 * PAD - left) / columns
    im = _screen(2 * PAD + len(themes) * row - GAP)
    longest = max((num(p) for _, prices in themes for p in prices if p is not None), key=len, default="0")
    size = next((s for s in range(58, 21, -2) if _width(longest, s) <= step - GAP - 16), 22)
    for r, (theme, prices) in enumerate(themes):
        y = PAD + r * row
        lit = any(p is not None for p in prices)
        box = (PAD, y, PAD + left - GAP, y + row - GAP)
        _cell(im, box, lit)
        if not _block(im, box, theme, 40, 18, WHITE if lit else (96, 110, 190)):
            return None
        for c, price in enumerate(prices):
            x = round(PAD + left + c * step)
            _cell(im, (x, y, round(PAD + left + (c + 1) * step) - GAP, y + row - GAP), price is not None)
            if price is not None:
                _write(im, x + (step - GAP) / 2, y + (row - GAP) / 2, num(price), size, GOLD, "center")
    return _jpeg(im)


def question(theme: str, price: str, text: str) -> bytes | None:
    """Экран с вопросом: сверху тема и цена, в центре текст."""
    if not 0 < len(_clean(text)) <= 900 or not _drawable(theme, text):  # длиннее всё равно не влезет
        return None
    im = _screen(760)
    right = _width(price, 56) + 50 if price else 0
    if not _block(im, (PAD, 16, round(WIDTH - PAD - right), 116), theme, 44, 20, GOLD, "left"):
        return None
    if price:
        _write(im, WIDTH - PAD - 18, 66, price, 56, GOLD, "right")
    _cell(im, (PAD, 124, WIDTH - PAD, 760 - PAD))
    return _jpeg(im) if _block(im, (PAD + 24, 140, WIDTH - PAD - 24, 760 - PAD - 16), text, 76, 30, WHITE) else None


def picture(path: Path, theme: str, price: str, text: str = "") -> bytes | None:
    """Экран с картинкой: сверху тема и цена, под картинкой текст вопроса."""
    text = _clean(text)
    if len(text) > 400 or not _drawable(theme, text):
        return None
    with Image.open(path) as source:
        photo = source.convert("RGB")
    # Холст растёт вместе с картинкой: мелкие детали в «найди на картинке» должны остаться.
    k = min(2.0, max(1.0, (photo.width + 2 * PAD) / WIDTH))
    width, pad, head = round(WIDTH * k), round(PAD * k), round(104 * k)
    room = (width - 2 * pad, round((820 if photo.width >= photo.height else 1150) * k))
    zoom = min(room[0] / photo.width, room[1] / photo.height, 2.0)
    if abs(zoom - 1) > .01:
        photo = photo.resize((max(1, round(photo.width * zoom)), max(1, round(photo.height * zoom))), Image.LANCZOS)
    fitted = _fit(text, width - 4 * pad, 330 * k, round(52 * k), round(28 * k)) if text else None
    if text and not fitted:
        return None
    below = round(len(fitted[1]) * fitted[0] * 1.22 + 36 * k) if fitted else 0
    im = _gradient((width, head + photo.height + (below or pad)), TOP, BOTTOM)
    im.paste(photo, ((width - photo.width) // 2, head))
    big = round(54 * k)
    right = _width(price, big) + 40 * k if price else 0
    if theme and not _block(im, (pad - 18, round(8 * k), round(width - pad - right), round(96 * k)), theme,
                            round(44 * k), round(20 * k), GOLD, "left"):
        return None
    if price:
        _write(im, width - pad, 52 * k, price, big, GOLD, "right")
    if fitted:
        letter, lines = fitted
        y = head + photo.height + below / 2 - (len(lines) - 1) * letter * 1.22 / 2
        for i, line in enumerate(lines):
            _write(im, width / 2, y + i * letter * 1.22, line, letter, WHITE, "center")
    return _jpeg(im)


def round_intro(title: str, name: str, themes: list[str]) -> bytes | None:
    """Заставка раунда со списком тем."""
    if len(themes) > 14 or not _drawable(name, *themes):
        return None
    row, top = (86 if len(themes) <= 8 else 66), 250
    im = _screen(top + len(themes) * row + PAD)
    _write(im, WIDTH / 2, 84, title, 92, GOLD, "center")
    if not _block(im, (PAD, 146, WIDTH - PAD, 236), name, 56, 26, WHITE):
        return None
    for i, theme in enumerate(themes):
        box = (150, top + i * row, WIDTH - 150, top + (i + 1) * row - GAP)
        _cell(im, box)
        if not _block(im, box, theme, 42, 20, WHITE):
            return None
    return _jpeg(im)


def scores(title: str, rows: list[tuple[str, str, int]]) -> bytes | None:
    """Счёт или итоги. [(значок или место, имя, очки)]."""
    if not 1 <= len(rows) <= 14 or not _drawable(title, *(name for _, name, _ in rows)):
        return None
    row, top = 104, 150
    im = _screen(top + len(rows) * row + PAD)
    if not _block(im, (PAD, 16, WIDTH - PAD, 136), title, 72, 28, GOLD):
        return None
    for i, (mark, name, score) in enumerate(rows):
        y = top + i * row
        _cell(im, (PAD, y, PAD + 100, y + row - GAP))
        _write(im, PAD + 50, y + (row - GAP) / 2, _clean(mark), 50, WHITE, "center")
        box = (PAD + 100 + GAP, y, 900, y + row - GAP)
        _cell(im, box)
        if not _block(im, box, name, 50, 20, WHITE, "left"):
            return None
        _cell(im, (900 + GAP, y, WIDTH - PAD, y + row - GAP))
        _write(im, WIDTH - PAD - 26, y + (row - GAP) / 2, num(score), 58, GOLD if score >= 0 else RED, "right")
    return _jpeg(im)
