"""Пак обычным текстом: импорт и экспорт, как «Импорт текста» в SIQuester."""
from __future__ import annotations

import re

from .pack import Item, PackError, Question, Round, Theme

EXAMPLE = """Раунд: Разминка
Тема: Зоопарк
100. Кто говорит «мяу»?
Ответ: Кошка / Кот
Комментарий: Иногда ещё и попугай
200. Самое высокое животное?
Ответ: Жираф

Финал
Тема: Космос
Первый человек в космосе
Ответ: Юрий Гагарин"""

_FIELD = re.compile(r"\s*(раунд|финал|тема|вопрос|ответ|зач[её]т|незач[её]т|комментарий|источник|автор)\b"
                    r"(?:\s*\d+)?\s*(?:[:.]|[-–—]\s|$)\s*(.*)", re.I | re.S)
_PRICE = re.compile(r"\s*(\d{1,6})\s*(?:[.):](?!\d)|[-–—]\s)\s*(.*)", re.S)
ICONS = {"image": "🖼", "audio": "🎵", "video": "🎬", "html": "🌐"}


def split_answers(text: str) -> list[str]:
    return [a.strip() for line in text.splitlines() for a in re.split(r"\s/\s|\s*;\s*", line) if a.strip()]


def parse(text: str, start_round: int = 1) -> list[Round]:
    rounds: list[Round] = []
    rnd: Round | None = None
    theme: Theme | None = None
    q: Question | None = None
    add = None  # куда дописывать строку-продолжение

    def new_round(name: str, final: bool = False) -> None:
        nonlocal rnd, theme, q, add
        rnd, theme, q, add = Round(name or ("Финал" if final else ""), final), None, None, None
        rounds.append(rnd)

    def new_theme(name: str) -> None:
        nonlocal theme, q, add
        if rnd is None:
            new_round("")
        theme, q, add = Theme(name), None, None
        rnd.themes.append(theme)

    def new_question(number: int | None, body: str) -> None:
        nonlocal q, add
        if theme is None:
            new_theme("")
        base = 0 if rnd.final else 100 * (start_round + sum(not r.final for r in rounds) - 1)
        if number is None:
            price = theme.questions[-1].price + base if theme.questions else base
        else:  # «1.», «2.» — это номер по порядку, а не цена
            price = number if number >= 10 or number == 0 else base * number
        q = Question(price)
        theme.questions.append(q)
        q.content = [Item("text", body)] if body else []

        def more(line: str) -> None:
            if q.content:
                q.content[0].value += "\n" + line
            else:
                q.content = [Item("text", line)]
        add = more

    for line in text.replace("\r", "").split("\n"):
        if not line.strip():
            continue
        m = _FIELD.fullmatch(line)
        key, rest = (m[1].lower().replace("ё", "е"), m[2].strip()) if m else ("", "")
        if key == "раунд":
            new_round(rest, "финал" in rest.lower())
        elif key == "финал":
            new_round(rest, True)
        elif key == "тема":
            new_theme(rest)
        elif key == "вопрос":
            number = re.match(r"\s*\S+\s+(\d+)", line)
            new_question(int(number[1]) if number else None, rest)
        elif key and q is not None:
            target = q
            if key in ("ответ", "зачет"):
                target.right += split_answers(rest)
                add = lambda x, t=target: t.right.extend(split_answers(x))  # noqa: E731
            elif key == "незачет":
                target.wrong += split_answers(rest)
                add = lambda x, t=target: t.wrong.extend(split_answers(x))  # noqa: E731
            elif key == "комментарий":
                target.info.comments = rest

                def add(x: str, t: Question = target) -> None:
                    t.info.comments = f"{t.info.comments}\n{x}".strip()
            elif key == "источник":
                target.info.sources += [rest] if rest else []
            else:
                target.info.authors += [rest] if rest else []
        elif m := _PRICE.fullmatch(line):
            new_question(int(m[1]), m[2].strip())
        elif theme is not None and (q is None or q.right and rnd.final):
            new_question(None, line.strip())
        elif add:
            add(line.strip())
    rounds = [r for r in rounds if any(t.questions for t in r.themes)]
    if not rounds:
        raise PackError("Не нашёл вопросов. Каждый вопрос начинается с цены: «100. Текст», а ниже — «Ответ: …».")
    return rounds


def _content(items: list[Item]) -> str:
    return "\n".join(i.value.strip() if i.type == "text" else f"[{ICONS[i.type]} файл]" for i in items)


def dump(rounds: list[Round]) -> str:
    out: list[str] = []
    for rnd in rounds:
        out += ["", ("Финал: " if rnd.final else "Раунд: ") + rnd.name]
        for theme in rnd.themes:
            out += ["", f"Тема: {theme.name}"]
            for q in theme.questions:
                body = _content(q.content)
                if q.answer_type == "select":
                    body += "".join(f"\n{label}) {q.option_text(label) or '[🖼]'}" for label, _ in q.options)
                out += [f"{q.price}. {body}", f"Ответ: {' / '.join(q.right)}"]
                out += [f"Незачёт: {' / '.join(q.wrong)}"] if q.wrong else []
                out += [f"Комментарий: {q.comments}"] if q.comments else []
                out += [f"Источник: {s}" for s in q.info.sources]
    return "\n".join(out).strip() + "\n"
