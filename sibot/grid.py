"""Сетка поверх картинки: в Телеграме нельзя ткнуть в точку, поэтому игрок называет клетку."""
from __future__ import annotations

import math
import re
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

LETTERS = "АБВГДЕЖЗИКЛМНОПРСТУФ"  # 20 букв, без Ё и Й
LONG_SIDE = 20
LATIN = str.maketrans("ABCEHKMOPTYX", "АВСЕНКМОРТУХ")
MIN_DEVIATION = 0.02  # как в SIGame


def shape(width: int, height: int) -> tuple[int, int]:
    """(столбцы, строки) — клетки примерно квадратные."""
    if width >= height:
        return LONG_SIDE, max(3, round(LONG_SIDE * height / width))
    return max(3, round(LONG_SIDE * width / height)), LONG_SIDE


def parse_cell(text: str, cols: int, rows: int) -> tuple[int, int] | None:
    """«Д7», «7 д», «клетка K-12» → (столбец, строка) с нуля."""
    text = text.upper().replace("Ё", "Е").translate(LATIN)
    m = re.search(r"(?<![А-ЯA-Z])([А-Я])[\s\-:.,]*(\d{1,2})(?!\d)", text)
    if m:
        letter, number = m[1], m[2]
    else:
        m = re.search(r"(?<!\d)(\d{1,2})[\s\-:.,]*([А-Я])(?![А-ЯA-Z])", text)
        if not m:
            return None
        number, letter = m[1], m[2]
    col, row = LETTERS.find(letter), int(number) - 1
    return (col, row) if 0 <= col < cols and 0 <= row < rows else None


def cell_name(cell: tuple[int, int]) -> str:
    return f"{LETTERS[cell[0]]}{cell[1] + 1}"


def is_hit(cell: tuple[int, int], point: tuple[float, float], deviation: float, width: int, height: int) -> bool:
    """Верно, если в клетке есть точка, которую засчитала бы SIGame.

    Как и в SIGame, расстояние меряется в долях высоты картинки.
    """
    cols, rows = shape(width, height)
    aspect = width / height
    px, py = point[0] * aspect, point[1]
    x = min(max(px, cell[0] / cols * aspect), (cell[0] + 1) / cols * aspect)
    y = min(max(py, cell[1] / rows), (cell[1] + 1) / rows)
    return math.hypot(px - x, py - y) <= max(MIN_DEVIATION, deviation) + 1e-9


def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for name in ("DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                 "arialbd.ttf", "Arial Bold.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def _load(path: Path) -> Image.Image:
    with Image.open(path) as im:
        im = im.convert("RGB")
    long_side = max(im.size)
    if long_side < 1280:  # подписи должны читаться и на маленьких картинках
        k = 1280 / long_side
        im = im.resize((round(im.width * k), round(im.height * k)), Image.LANCZOS)
    return im


def _jpeg(im: Image.Image) -> bytes:
    buf = BytesIO()
    im.save(buf, "JPEG", quality=88)
    return buf.getvalue()


def draw_grid(path: Path) -> bytes:
    im = _load(path)
    cols, rows = shape(*im.size)
    cw, ch = im.width / cols, im.height / rows
    margin = round(min(cw, ch) * 0.62)
    canvas = Image.new("RGB", (im.width + 2 * margin, im.height + 2 * margin), (24, 26, 40))
    overlay = Image.new("RGBA", im.size, (0, 0, 0, 0))
    lines = ImageDraw.Draw(overlay)
    for c in range(1, cols):
        x = round(c * cw)
        lines.line([(x + 1, 0), (x + 1, im.height)], fill=(0, 0, 0, 110))
        lines.line([(x, 0), (x, im.height)], fill=(255, 255, 255, 150))
    for r in range(1, rows):
        y = round(r * ch)
        lines.line([(0, y + 1), (im.width, y + 1)], fill=(0, 0, 0, 110))
        lines.line([(0, y), (im.width, y)], fill=(255, 255, 255, 150))
    canvas.paste(Image.alpha_composite(im.convert("RGBA"), overlay).convert("RGB"), (margin, margin))
    draw, font = ImageDraw.Draw(canvas), _font(round(margin * 0.72))
    for c in range(cols):
        for y in (margin / 2, canvas.height - margin / 2):
            draw.text((margin + (c + .5) * cw, y), LETTERS[c], font=font, fill="white", anchor="mm")
    for r in range(rows):
        for x in (margin / 2, canvas.width - margin / 2):
            draw.text((x, margin + (r + .5) * ch), str(r + 1), font=font, fill="white", anchor="mm")
    return _jpeg(canvas)


def draw_answer(path: Path, point: tuple[float, float], deviation: float) -> bytes:
    im = _load(path)
    x, y = point[0] * im.width, point[1] * im.height
    r = max(MIN_DEVIATION, deviation) * im.height
    draw, w = ImageDraw.Draw(im), max(4, im.height // 150)
    draw.ellipse([x - r - w, y - r - w, x + r + w, y + r + w], outline="white", width=3 * w)
    draw.ellipse([x - r, y - r, x + r, y + r], outline=(230, 30, 60), width=w)
    return _jpeg(im)
