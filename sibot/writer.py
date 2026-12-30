"""Запись content.xml версии 5 — в том же виде, в каком её пишет SIPackages из SIQuester."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET

from .pack import Info, Item, Pack, Question

NAMESPACE = "https://github.com/VladimirKhil/SI/blob/master/assets/siq_5.xsd"
_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")  # этого в XML быть не может


def clean(text: str) -> str:
    return _BAD.sub("", text)


def _sub(parent: ET.Element, tag: str, text: str | None = None, **attrs: object) -> ET.Element:
    el = ET.SubElement(parent, tag, {k: clean(str(v)) for k, v in attrs.items() if v not in ("", None)})
    if text is not None:
        el.text = clean(text)
    return el


def _info(parent: ET.Element, info: Info) -> None:
    if not (info.authors or info.sources or info.comments or info.showman):
        return
    el = _sub(parent, "info")
    for group, tag, values in (("authors", "author", info.authors), ("sources", "source", info.sources)):
        if values:
            box = _sub(el, group)
            for value in values:
                _sub(box, tag, value)
    if info.comments:
        _sub(el, "comments", info.comments)
    if info.showman:
        _sub(el, "showmanComments", info.showman)


def _seconds(value: float) -> str:
    ms = round(value * 1000)
    base = f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02}"
    return base + (f".{ms % 1000:03}0000" if ms % 1000 else "")


def _content(parent: ET.Element, items: list[Item]) -> None:
    for item in items:
        el = _sub(parent, "item", item.value)
        if item.type != "text":
            el.set("type", item.type)
        if item.is_ref:
            el.set("isRef", "True")
        placement = item.placement or ("background" if item.type == "audio" else "")
        if placement and not (placement == "screen" and item.type != "audio"):
            el.set("placement", placement)
        if item.duration:
            el.set("duration", _seconds(item.duration))
        if not item.wait:
            el.set("waitForFinish", "False")


def _question(parent: ET.Element, q: Question) -> None:
    el = _sub(parent, "question", price=q.price, type=q.type)
    _info(el, q.info)
    params = _sub(el, "params")

    def param(name: str, value: str) -> None:
        if value:
            _sub(params, "param", value, name=name)

    if q.type.startswith("secret"):
        low, high, step = q.price_set or (q.price, q.price, 0)
        param("selectionMode", q.selection_mode)
        box = _sub(params, "param", name="price", type="numberSet")
        _sub(box, "numberSet", minimum=low, maximum=high, step=step)
        if q.type != "secretNoQuestion":
            param("theme", q.theme)
    _content(_sub(params, "param", name="question", type="content"), q.content)
    if q.answer:
        _content(_sub(params, "param", name="answer", type="content"), q.answer)
    if q.answer_type != "text":
        param("answerType", q.answer_type)
    if q.answer_type == "select":
        box = _sub(params, "param", name="answerOptions", type="group")
        for label, items in q.options:
            _content(_sub(box, "param", name=label, type="content"), items)
    if q.answer_type in ("point", "number") and q.deviation:
        param("answerDeviation", f"{q.deviation:g}")
    if q.duration:
        param("answerDuration", str(q.duration))
    right = _sub(el, "right")
    for value in q.right or [""]:
        _sub(right, "answer", value)
    if q.wrong:
        wrong = _sub(el, "wrong")
        for value in q.wrong:
            _sub(wrong, "answer", value)


def to_xml(pack: Pack, hashes: dict[str, str] | None = None) -> bytes:
    root = ET.Element("package", {"xmlns": NAMESPACE, "name": clean(pack.name), "version": "5"})
    for key, value in (("id", pack.id), ("restriction", pack.restriction), ("date", pack.date),
                       ("publisher", pack.publisher), ("difficulty", pack.difficulty or ""),
                       ("logo", pack.logo and f"@{pack.logo}"), ("language", pack.language)):
        if value:
            root.set(key, clean(str(value)))
    if pack.tags:
        box = _sub(root, "tags")
        for tag in pack.tags:
            _sub(box, "tag", tag)
    if hashes:
        box = _sub(root, "files")
        for name in sorted(hashes):
            _sub(box, "file", name=name, hash=hashes[name])
    _info(root, pack.info)
    if pack.rounds:
        rounds = _sub(root, "rounds")
    for rnd in pack.rounds:
        r = _sub(rounds, "round", type="final" if rnd.final else "")
        r.set("name", clean(rnd.name))
        _info(r, rnd.info)
        themes = _sub(r, "themes") if rnd.themes else None
        for theme in rnd.themes:
            t = _sub(themes, "theme")
            t.set("name", clean(theme.name))
            _info(t, theme.info)
            questions = _sub(t, "questions") if theme.questions else None
            for q in theme.questions:
                _question(questions, q)
    return b'<?xml version="1.0" encoding="utf-8"?>' + ET.tostring(root, "utf-8")
