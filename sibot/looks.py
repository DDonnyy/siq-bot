"""Красивые карточки: Rich HTML для sendRichMessage (Bot API 10+). Тексты на входе уже экранированы."""
from __future__ import annotations

import html
import itertools
import re
from typing import TYPE_CHECKING, Iterable

if TYPE_CHECKING:
    from .game import Game, Player


def _br(text: str) -> str:
    return text.strip().replace("\n", "<br>")


def _heading(text: str) -> str:
    return f"<h3>{_br(re.sub(r'</?b>', '', text))}</h3>"


def _num(value: int) -> str:
    return f"{value:,}".replace(",", " ").replace("-", "−")


def _table(rows: Iterable[tuple[str, ...]], head: tuple[str, ...], right: int) -> str:
    """right — с какого столбца прижимать вправо."""
    def line(cells: tuple[str, ...], tag: str) -> str:
        return "<tr>" + "".join(
            f'<{tag} align="{"right" if i >= right else "left"}">{c}</{tag}>' for i, c in enumerate(cells)) + "</tr>"
    return f"<table striped compact>{line(head, 'th')}{''.join(line(r, 'td') for r in rows)}</table>"


def _name(player: Player) -> str:
    return html.escape(player.name, quote=False)


def card(text: str) -> str:
    """Обычный текст → карточка: первый абзац — заголовок, курсив в конце — подвал, остальное — цитаты."""
    head, *parts = filter(None, text.split("\n\n"))
    footer = f"<footer>{_br(re.sub(r'</?i>', '', parts.pop()))}</footer>" if parts and parts[-1].startswith("<i>") else ""
    return _heading(head) + "".join(f"<blockquote>{_br(p)}</blockquote>" for p in parts) + footer


def question(header: str, texts: list[str], footer: str) -> str:
    title, _, note = header.partition("\n")
    return ((_heading(title) if title else "") + (f"<p>{_br(note)}</p>" if note.strip() else "")
            + "".join(f"<blockquote>{_br(t)}</blockquote>" for t in texts if t.strip())
            + (f"<p>{_br(footer)}</p>" if footer else ""))


def scores(game: Game, title: str, below: str = "") -> str:
    rows = [("👉" if p.id == game.chooser else str(i), _name(p), f"<b>{_num(p.score)}</b>")
            for i, p in enumerate(game.ranking(), 1)]
    table = _table(rows, ("", "Игрок", "Очки"), 2) if rows else ""
    return _heading(title) + table + (f"<p>{_br(below)}</p>" if below else "")


def results(game: Game) -> str:
    ranking = game.ranking()
    if not ranking:
        return "<h2>🎉 Игра окончена!</h2><p>Никто не играл.</p>"
    places = itertools.chain("🥇🥈🥉", map(str, itertools.count(4)))
    rows = [(m, _name(p), f"<b>{_num(p.score)}</b>", str(p.right), str(p.wrong)) for m, p in zip(places, ranking)]
    best = [_name(p) for p in ranking if p.score == ranking[0].score]
    winner = f"🏆 Победа: {best[0]}" if len(best) == 1 else f"🤝 Ничья: {', '.join(best)}"
    return f"<h2>🎉 Игра окончена!</h2><aside>{winner}</aside>" + _table(rows, ("", "Игрок", "Очки", "✅", "❌"), 2)


def round_intro(title: str, comment: str, themes: list[str]) -> str:
    return (f"<h2>{_br(title)}</h2>" + (f"<blockquote>{_br(comment)}</blockquote>" if comment else "")
            + "<ul>" + "".join(f"<li>{_br(t)}</li>" for t in themes) + "</ul>")
