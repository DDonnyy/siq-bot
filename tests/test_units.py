import json
import pytest

from sibot import grid, rules
from sibot.game import _chunks
from sibot.pack import Archive, PackError

from . import packs


@pytest.mark.parametrize("text,cell", [
    ("Д7", (4, 6)), ("д 7", (4, 6)), ("7Д", (4, 6)), ("клетка Д-7", (4, 6)), ("A1", (0, 0)), ("k11", (9, 10)),
    ("Д12", None), ("Ф1", (19, 0)), ("привет", None), ("я думаю 5", None), ("Д77", None)])
def test_cells(text, cell):
    assert grid.parse_cell(text, 20, 11) == cell


def test_hit_uses_image_height_like_sigame():
    # Допуск 0.1 — это 10% высоты: по ширине картинки 2:1 выходит только 5%.
    assert grid.is_hit((10, 5), (0.5, 0.5), 0.02, 2000, 1000)
    assert grid.is_hit((11, 5), (0.5, 0.55), 0.1, 2000, 1000)
    assert not grid.is_hit((12, 5), (0.5, 0.55), 0.1, 2000, 1000)


@pytest.mark.parametrize("answer,right,ok", [
    ("олаф", "Олаф - Холодное сердце", True), ("холодное сердце", "Олаф - Холодное сердце", True),
    ("снежный шр", "Снежный шар", True), ("ёлка", "Елка", True), ("90", "Девяносто дней (90)", True),
    ("1941", "1945", False), ("кот", "кит", False), ("", "кит", False), ("не знаю", "Омела", False)])
def test_auto_check(answer, right, ok):
    assert rules.looks_right(answer, [right]) is ok


def test_number():
    assert rules.number_right("примерно 1 005", ["1000"], 5)
    assert not rules.number_right("1006", ["1000"], 5)
    assert not rules.number_right("много", ["1000"], 5)


def test_v4_pack(tmp_path):
    xml = '''<?xml version="1.0"?><package name="Старый" version="4"><info><authors><author>Я</author></authors></info>
    <rounds><round name="1"><themes><theme name="Т"><questions>
    <question price="100"><type name="bagcat"><param name="theme">Коты</param><param name="cost">[100;500]/200</param>
      <param name="self">true</param><param name="knows">before</param></type>
      <scenario><atom type="say">Устно</atom><atom type="voice">@a.mp3</atom><atom type="marker"/><atom>Пояснение</atom></scenario>
      <right><answer>Да</answer><answer/></right></question>
    <question price="-1"><scenario/><right/></question>
    <question price="200"><type name="auction"/><scenario><atom>В</atom></scenario><right><answer>О</answer></right></question>
    </questions></theme></themes></round><round name="Ф" type="final"><themes/></round></rounds></package>'''
    with Archive(packs.write(tmp_path / "a.siq", xml, {"Audio/a.mp3": b"x"})) as a:
        cat, stake = a.pack.rounds[0].themes[0].questions
        assert len(a.pack.rounds) == 1
        assert (cat.type, cat.theme, cat.price_set, cat.selection_mode) == ("secretPublicPrice", "Коты", (100, 500, 200), "any")
        assert [i.type for i in cat.content] == ["text", "audio"] and cat.answer[0].value == "Пояснение"
        assert a.find(cat.content[1]) == "Audio/a.mp3" and cat.right == ["Да"]
        assert stake.type == "stake"


def test_bad_files(tmp_path):
    (tmp_path / "x.siq").write_bytes(b"nope")
    with pytest.raises(PackError):
        Archive(tmp_path / "x.siq")
    with pytest.raises(PackError):
        Archive(packs.write(tmp_path / "y.siq", "<package><rounds/></package>"))
    with pytest.raises(PackError):
        Archive(packs.write(tmp_path / "z.siq", '<!DOCTYPE a [<!ENTITY b "c">]><package/>'))


def test_chunks():
    parts = _chunks("слово " * 2000)
    assert all(len(p) <= 3900 for p in parts) and sum(p.count("слово") for p in parts) == 2000


@pytest.mark.parametrize("value,system,want", [
    ("", {}, None),
    ("", {"https": "http://127.0.0.1:10809"}, "http://127.0.0.1:10809"),
    ("", {"https": "https://127.0.0.1:10809"}, "http://127.0.0.1:10809"),
    ("off", {"https": "http://127.0.0.1:10809"}, None),
    ("127.0.0.1:1", {}, "http://127.0.0.1:1"),
    ("socks5://u:p@h:2", {"https": "http://127.0.0.1:10809"}, "socks5://u:p@h:2")])
def test_proxy_choice(monkeypatch, value, system, want):
    from sibot import __main__ as app
    monkeypatch.setenv("PROXY", value)
    monkeypatch.setattr(app, "getproxies", lambda: system)
    assert app.find_proxy() == want


def test_telethon_proxy():
    from sibot.download import telethon_proxy
    assert telethon_proxy(None) is None
    assert telethon_proxy("socks5://u:p%40@h:2") == {
        "proxy_type": "socks5", "addr": "h", "port": 2, "rdns": True, "username": "u", "password": "p@"}


def test_tv_screens():
    from sibot import tv
    ok = [tv.board([("🥂Новогодний стол", [100, None, 300]), ("Сыграна", [None, None])]),
          tv.question("🕰️ Тема", "1 000", "Вопрос\nв две строки 🎄"), tv.question("Тема", "", "Без цены"),
          tv.round_intro("РАУНД 1", "Имя", ["А", "Б"]), tv.scores("Счёт", [("👉", "Аня", 100), ("2", "Петя", -100)])]
    assert all(data and data[:2] == b"\xff\xd8" for data in ok)
    # Что красиво не нарисовать, уходит карточкой.
    assert tv.question("Тема", "100", "слово " * 800) is None
    assert tv.question("Тема", "100", "Ы" * 200) is None
    assert tv.scores("Счёт", [("1", "\U0001d4d3\U0001d4ea\U0001d4f7", 5)]) is None
    assert tv.scores("Счёт", []) is None and tv.board([]) is None


def test_pult_data_always_fits():
    from sibot import pult
    state = {"th": "Ы" * 300, "pr": "1 000", "q": "\"ы\n" * 900, "a": "🎄" * 900, "st": "🎄" * 400, "s": "abcd1234", "k": "j",
             "t": 1798000000.5, "d": 15}
    packed = pult.pack(state)
    assert len(packed.encode()) <= pult.LIMIT
    data = json.loads(packed)
    assert (data["s"], data["k"], data["t"]) == ("abcd1234", "j", 1798000000.5) and data["a"] and data["st"]
    assert pult.plain("<b>Кот &amp; пёс</b>") == "Кот & пёс"
