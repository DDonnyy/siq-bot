"""Настройки игры (по мотивам AppSettings из SIGame) и автопроверка ответов."""
from __future__ import annotations

import re
from difflib import SequenceMatcher

# ключ: (подпись, [(значение, как показать)…]); первое значение — по умолчанию
SETTINGS: dict[str, tuple[str, list[tuple[object, str]]]] = {
    "mode": ("🎮 Режим", [
        ("classic", "Классика"), ("simple", "Простой: по порядку"),
        ("quiz", "Квиз: отвечают все"), ("turns", "По очереди, без риска")]),
    "media_wait": ("🎬 Кнопка", [(True, "когда медиа доиграло"), (False, "сразу, во время медиа")]),
    "false_start": ("🚫 Фальстарт", [(-1, "нет: кнопки не видно, пока рано"), (3, "блок 3 с"), (5, "блок 5 с"), (0, "без наказания")]),
    "buttons": ("🔴 Отвечает", [("first", "кто первый нажал"), ("random", "случайный из нажавших за 0,3 с")]),
    "oral": ("🗣 Устная игра", [(False, "нет, ответы пишем"), (True, "да, отвечаем вслух")]),
    "think": ("⏱ На нажатие", [(15, "15 с"), (20, "20 с"), (30, "30 с"), (45, "45 с"), (10, "10 с")]),
    "answer": ("⌨️ На ответ", [(30, "30 с"), (45, "45 с"), (60, "60 с"), (20, "20 с")]),
    "penalty": ("➖ Штраф за ошибку", [(True, "есть"), (False, "нет")]),
    "managed": ("▶️ Темп", [(False, "автоматический"), (True, "ведущий жмёт «Дальше»")]),
    "round_time": ("⏳ Лимит раунда", [(0, "нет"), (30, "30 мин"), (60, "60 мин"), (90, "90 мин")]),
    "look": ("✨ Оформление", [("tv", "как в «Своей игре»"), ("cards", "карточки"), ("plain", "простой текст")]),
    "clean": ("🧹 Прошлые вопросы", [(True, "удалять из чата"), (False, "оставлять")]),
    "pult": ("🎛 Пульт ведущего", [("widget", "виджет"), ("plain", "обычные кнопки")]),
    "solo": ("🧪 Тест в одиночку", [(False, "нет"), (True, "ведущий может играть")]),
    "final_all": ("🏁 Финал", [(True, "играем все темы"), (False, "одна тема, остальные убирают")]),
    "final_everyone": ("👥 В финале", [(True, "играют все"), (False, "только со счётом > 0")]),
    "final_safe": ("🛡 Несгораемая сумма в финале", [(1000, "1 000"), (2000, "2 000"), (500, "500"), (0, "нет")]),
}


def defaults() -> dict:
    return {key: options[0][0] for key, (_, options) in SETTINGS.items()}


def label(settings: dict, key: str) -> str:
    title, options = SETTINGS[key]
    return f"{title}: {dict(options).get(settings[key], settings[key])}"


def cycle(settings: dict, key: str) -> None:
    values = [v for v, _ in SETTINGS[key][1]]
    index = values.index(settings[key]) if settings[key] in values else -1
    settings[key] = values[(index + 1) % len(values)]


# --- автопроверка (игра без ведущего) ---------------------------------------

def _clean(text: str) -> str:
    return " ".join(re.sub(r"[^\w]+", " ", text.lower().replace("ё", "е")).split())


def _variants(right: str) -> set[str]:
    """«Олаф - Холодное сердце», «Ноль (0)» → целиком и по частям."""
    parts = [right, *re.split(r"\s[-–—]\s|[/(),;]", right)]
    return {c for c in map(_clean, parts) if c}


def _digits(text: str) -> str:
    return "".join(re.findall(r"\d", text))


def looks_right(answer: str, rights: list[str]) -> bool:
    given = _clean(answer)
    if not given:
        return False
    for right in rights:
        for want in _variants(right):
            if given == want:
                return True
            if len(want) >= 4 and _digits(given) == _digits(want) \
                    and SequenceMatcher(None, given, want).ratio() >= 0.8:
                return True
    return False


def parse_number(text: str) -> float | None:
    m = re.search(r"[-−]?\d[\d\s]*(?:[.,]\d+)?", text or "")
    if not m:
        return None
    return float(re.sub(r"\s", "", m[0]).replace("−", "-").replace(",", "."))


def number_right(answer: str, rights: list[str], deviation: float) -> bool:
    given = parse_number(answer)
    return given is not None and any(
        (want := parse_number(r)) is not None and abs(given - want) <= deviation + 1e-9 for r in rights)
