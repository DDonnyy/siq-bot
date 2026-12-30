"""Пульт ведущего — HTML-виджет (HTML Bubble) в личке: sendWidget из Bot API 10.4.

В группы виджеты пока отправлять нельзя, поэтому он только у ведущего. Код виджета после отправки
не меняется: всё, что на нём видно, приходит в chat_data — это JSON до 1024 байт.
"""
from __future__ import annotations

import html
import json
import re
from pathlib import Path

HTML = Path(__file__).with_name("pult.html").read_text("utf-8")
LIMIT = 1024


def plain(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def pack(state: dict) -> str:
    """Состояние → chat_data. Длинные тексты ужимаются, пока не влезет."""
    for limit in (400, 250, 160, 110, 80, 50, 25):
        data = {k: _cut(v, limit if k != "a" else limit * 2) if isinstance(v, str) else v
                for k, v in state.items() if v not in ("", None, 0)}
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        if len(text.encode()) <= LIMIT:
            return text
    return "{}"
