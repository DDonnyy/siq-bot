"""Редактор: запись .siq, импорт текста и создание пака в имитации Телеграма."""
import random
import re
import zipfile
from pathlib import Path

import pytest
from aiogram.types import User

from sibot import plaintext
from sibot.drafts import Drafts, append_item, brackets_ok, make_rounds
from sibot.pack import Archive, Item, PackError, parse_xml
from sibot.writer import to_xml

from . import packs
from .crowd import HOST, Crowd, begin, lobby, people, setup
from .world import buttons

ME = User(id=300, is_bot=False, first_name="Автор <&>")


@pytest.fixture
def files(tmp_path):
    out = {}
    for name, data in packs.media(tmp_path / "m").items():
        out[name.split("/")[0]] = path = tmp_path / "src" / f"f{Path(name).suffix}"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)
    return out


async def new_pack(world, template="Мини", name="Мой <пак> & я"):
    await world.write(ME, "/create")
    await world.press(ME, "Новый пак")
    await world.press(ME, template)
    await world.write(ME, name)


def draft_of(world):
    return world.dispatcher["editor"].session(ME).draft


# --- формат и текст ---------------------------------------------------------------

def test_text_import():
    rounds = plaintext.parse(plaintext.EXAMPLE)
    assert [(r.name, r.final) for r in rounds] == [("Разминка", False), ("Финал", True)]
    first, second = rounds[0].themes[0].questions
    assert (first.price, first.right, first.comments) == (100, ["Кошка", "Кот"], "Иногда ещё и попугай")
    assert (second.price, second.right) == (200, ["Жираф"])
    assert rounds[1].themes[0].questions[0].price == 0
    again = plaintext.parse(plaintext.dump(rounds))
    assert to_xml(parse_xml(b"<package/>")) and [t.questions for r in again for t in r.themes] == \
        [t.questions for r in rounds for t in r.themes]


def test_text_import_numbers_and_multiline():
    rounds = plaintext.parse("Тема: А\n1. Первый\nвторая строка\nОтвет: 3.14\n2) 1.5 литра это сколько?\nОтвет: мало", 2)
    a, b = rounds[0].themes[0].questions
    assert (a.price, a.content[0].value, a.right) == (200, "Первый\nвторая строка", ["3.14"])
    assert (b.price, b.content[0].value) == (400, "1.5 литра это сколько?")
    with pytest.raises(PackError):
        plaintext.parse("просто текст")


def test_template_matches_siquester():
    rounds = make_rounds(3, 6, 5, 100, 7)
    assert [q.price for q in rounds[2].themes[0].questions] == [300, 600, 900, 1200, 1500]
    assert rounds[3].final and len(rounds[3].themes) == 7


def test_content_order():
    items = []
    for kind in ("text", "audio", "image", "audio"):
        append_item(items, Item(kind, "x"))
    assert [i.wait for i in items] == [False, False, True, True]
    assert brackets_ok("a (b) c") and not brackets_ok(")(") and not brackets_ok("(")


def test_xml_roundtrip_keeps_everything():
    xml = packs.NS and f'''<package name="П" version="5" id="i" restriction="12+" date="1" publisher="p" difficulty="3"
      logo="@l.png" language="ru-RU" xmlns="{packs.NS}"><tags><tag>Т</tag></tags><info><authors><author>А</author></authors></info>
      <rounds><round name="Р"><info><comments>к</comments></info><themes><theme name="Т"><questions>
      <question price="1" type="secret"><info><sources><source>с</source></sources><showmanComments>в</showmanComments></info><params>
      <param name="selectionMode">any</param><param name="price" type="numberSet"><numberSet minimum="1" maximum="5" step="2"/></param>
      <param name="theme">Тайна</param><param name="question" type="content"><item type="audio" isRef="True" placement="background"
      duration="00:00:05.5000000" waitForFinish="False">a.mp3</item><item placement="replic">т</item></param>
      <param name="answer" type="content"><item>о</item></param><param name="answerType">select</param><param name="answerOptions" type="group">
      <param name="A" type="content"><item>а</item></param><param name="B" type="content"><item type="image" isRef="True">b.png</item></param>
      </param><param name="answerDuration">7</param></params><right><answer>B</answer></right><wrong><answer>н</answer></wrong></question>
      </questions></theme></themes></round></rounds></package>'''.encode()
    pack = parse_xml(xml)
    assert pack.rounds[0].themes[0].questions[0].content[0].duration == 5.5
    assert parse_xml(to_xml(pack)) == pack


def test_change_rolls_back(tmp_path):
    draft = Drafts(tmp_path).create(1, "я", make_rounds(1, 1, 1, 100, 0))
    with pytest.raises(ZeroDivisionError):
        with draft.change() as pack:
            pack.name = "x"
            1 / 0
    assert draft.pack.name == "Новый пак" and not draft.undo_stack
    with draft.change() as pack:
        pack.name = "y"
    assert Drafts(tmp_path).of(1)[0].pack.name == "y"
    assert draft.undo() and draft.pack.name == "Новый пак"


# --- в Телеграме ---------------------------------------------------------------------

async def test_create_fill_export_play(tmp_path, files):
    world, hub = setup(tmp_path)
    await new_pack(world)
    text = await world.press(ME, "Заполнять подряд")
    for t in range(3):
        assert "Как называется тема" in world.screen(ME).text
        await world.write(ME, f"Тема <{t}>")
        for q in range(5):
            if q == 0:
                await world.send(ME, files["Images"], "photo", "Что на картинке?")
            elif q == 1:
                await world.send(ME, files["Audio"], "audio", "0:00-0:01")
            elif q == 2:
                await world.send(ME, files["Video"], "video")
            elif q == 3:
                await world.write(ME, "Вопрос & ответ\nОтвет: Раз / Два\nКомментарий: вот")
                continue
            else:
                await world.write(ME, "Текст <b>")
            await world.write(ME, "да\nага")
    text = world.screen(ME).text
    assert "Дальше всё заполнено" in text
    draft = draft_of(world)
    assert not draft.problems(), draft.problems()
    qs = draft.pack.rounds[0].themes[0].questions
    assert [i.type for i in qs[0].content] == ["text", "image"] and qs[0].right == ["да", "ага"]
    assert qs[3].right == ["Раз", "Два"] and qs[3].comments == "вот"

    await world.press(ME, "К паку")
    await world.press(ME, "Скачать .siq")
    assert not list((tmp_path / "data" / "exports").glob("*/*"))
    assert "Мой пак & я.siq" in world.names
    siq = draft.build(tmp_path / "out.siq")
    with zipfile.ZipFile(siq) as z:
        assert "quality.marker" in z.namelist() and z.testzip() is None
    with Archive(siq, playable=False) as archive:
        assert archive.pack == draft.pack
        assert all(archive.find(i) for i in archive.pack.items() if i.is_ref)

    assert "готов к игре" in await world.press(ME, "Для игры")
    first = draft.published
    await world.press(ME, "Для игры")
    assert draft.published == first and len(hub.library.list()) == 1  # тот же пак не плодится
    with draft.change() as pack:
        pack.name = "Второй"
    await world.write(ME, "/create")
    await world.press(ME, "Второй")
    await world.press(ME, "Для игры")
    assert [n for _, n in hub.library.list()] == ["Второй"]

    players = people(2)
    game = await lobby(world, hub, draft.build(tmp_path / "play.siq"), players)
    await begin(world, game, HOST)
    await Crowd(world, hub, players).drive(game)
    assert game.status == "over"


async def test_question_types(tmp_path, files):
    world, hub = setup(tmp_path)
    await new_pack(world)
    await world.press(ME, "Раунд 1")
    await world.press(ME, "Тема 1")
    await world.write(ME, "100. Сколько?\nОтвет: 5\n150. Ещё\nОтвет: два")
    theme = lambda: draft_of(world).pack.rounds[0].themes[0]  # noqa: E731
    assert [q.price for q in theme().questions] == [100, 200, 300, 400, 500, 150]
    await world.press(ME, "По цене")
    await world.press(ME, "100 ·")
    # число с допуском
    await world.press(ME, "Вид ответа")
    await world.press(ME, "Число")
    await world.write(ME, "много")
    assert "Нужно число" in world.screen(ME).text
    await world.write(ME, "1 961 ± 2,5")
    q = theme().questions[0]
    assert (q.answer_type, q.right, q.deviation) == ("number", ["1961"], 2.5)
    # варианты
    await world.press(ME, "Вид ответа")
    await world.press(ME, "Варианты")
    await world.write(ME, "A. Лев\n+ Тигр\nСлон")
    q = theme().questions[0]
    assert q.right == ["B"] and q.option_text("A") == "Лев"
    await world.press(ME, "🔤 Варианты")
    await world.press(ME, "➕ Вариант")
    await world.send(ME, files["Images"], "photo", "подпись")
    assert [i.type for i in theme().questions[0].options[3][1]] == ["image"]
    await world.press(ME, "К вариантам")
    await world.press(ME, "🗑")
    q = theme().questions[0]
    assert q.right == ["A"] and [x for x, _ in q.options] == ["A", "B", "C"]
    await world.press(ME, "К вопросу")
    # кот в мешке
    await world.press(ME, "Тип")
    await world.press(ME, "Кот в мешке")
    await world.press(ME, "🐱 Тема")
    await world.write(ME, "Секрет")
    await world.press(ME, "🐱 Цена")
    await world.write(ME, "200-1000/200")
    await world.press(ME, "🐱 Кому")
    q = theme().questions[0]
    assert (q.type, q.theme, q.price_set, q.selection_mode) == ("secret", "Секрет", (200, 1000, 200), "any")
    await world.press(ME, "Посмотреть")
    # точка
    await world.press(ME, "След.")
    await world.press(ME, "Вид ответа")
    await world.press(ME, "Точка")
    assert "Сначала добавь" in world.popups[-1][1]
    await world.press(ME, "К вопросу")
    await world.press(ME, "❓ Вопрос")
    await world.send(ME, files["Images"], "document")
    await world.press(ME, "К вопросу")
    await world.press(ME, "Вид ответа")
    await world.press(ME, "Точка")
    await world.write(ME, "Д3")
    q = theme().questions[1]
    assert q.point() == (0.225, 0.25) and q.deviation == 0.08
    await world.press(ME, "Размер точки")
    await world.press(ME, "большая")
    assert theme().questions[1].deviation == 0.15
    with Archive(draft_of(world).build(tmp_path / "x.siq")) as archive:
        assert [q.answer_type for q in archive.pack.rounds[0].themes[0].questions] == ["select", "point"]


async def test_structure_undo_and_stale(tmp_path):
    world, hub = setup(tmp_path)
    await new_pack(world, "Короткий")
    pack = lambda: draft_of(world).pack  # noqa: E731
    await world.press(ME, "➕ Раунд")
    assert [r.name for r in pack().rounds] == ["Раунд 1", "Раунд 2", "Раунд 3", "Финал"]
    await world.press(ME, "➕ Тема")
    await world.write(ME, "Новая")
    assert [q.price for q in pack().rounds[2].themes[0].questions] == [300, 600, 900, 1200, 1500]
    await world.press(ME, "Выше")  # с края — в соседний раунд
    assert pack().rounds[1].themes[-1].name == "Новая" and not pack().rounds[2].themes
    old = world.screen(ME)
    await world.press(ME, "Копия")
    await world.press(ME, "🗑 Тему")
    assert len(pack().rounds[1].themes) == 5
    await world.press(ME, "Отменить")
    assert len(pack().rounds[1].themes) == 6
    delete = next(b for b in buttons(old) if "🗑" in b.text)
    await world.click(ME, old, delete.callback_data)  # кнопка со старого экрана ничего не портит
    assert len(pack().rounds[1].themes) == 6 and "устарел" in world.popups[-1][1]
    await world.press(ME, "Цены")
    await world.write(ME, "50 25")
    assert [q.price for q in pack().rounds[1].themes[0].questions][:3] == [50, 75, 100]
    await world.press(ME, "К паку")
    await world.press(ME, "Проверка")
    await world.press(ME, "3")
    world.opened.add(301)
    await world.click(User(id=301, is_bot=False, first_name="чужой"), world.screen(ME),
                      buttons(world.screen(ME))[0].callback_data)
    assert "больше нет" in world.popups[-1][1]


async def test_open_existing(tmp_path, files):
    data = packs.media(tmp_path / "m")
    name = next(n for n in data if n.startswith("Images"))
    q = packs.question(100, packs.ref("image", "Ответ Омела.png") + packs.ref("video", "v.webm"), "Омела")
    src = packs.pack(tmp_path / "чужой.SIQ", [q, q], final=[q], files=data)
    world, hub = setup(tmp_path)
    await world.write(ME, "/create")
    await world.press(ME, "Открыть .siq")
    await world.write(ME, "нет файла")
    assert "Нужен файл" in world.screen(ME).text
    await world.send(ME, src)
    draft = draft_of(world)
    assert draft.pack.question_count == 3 and not hub.library.list()
    assert len(draft.used_files()) == 2 and name.split("/")[1] not in str(draft.used_files())
    assert "Проверка" in " ".join(b.text for b in buttons(world.screen(ME)))
    await world.press(ME, "Проверка")
    await world.press(ME, "Привести медиа")
    assert {Path(i.value).suffix for i in draft.pack.items()} == {".png", ".mp4"} and not draft.problems()
    await world.press(ME, "К паку")
    await world.press(ME, "Добавить .siq")
    await world.send(ME, src)
    assert len(draft.pack.rounds) == 4
    await world.press(ME, "Найти")
    await world.write(ME, "омел")
    assert "Нашлось: 6" in world.screen(ME).text
    # пак, присланный просто так, идёт в библиотеку, но его можно открыть в редакторе
    await world.press(ME, "К паку")
    await world.press(ME, "Мои паки")
    await world.send(ME, src)
    assert len(hub.library.list()) == 1
    await world.press(ME, "Открыть в редакторе")
    assert draft_of(world) is not draft and draft_of(world).pack.question_count == 3


async def test_text_in_parts(tmp_path):
    world, hub = setup(tmp_path)
    await new_pack(world, "Из текста")
    await world.write(ME, "Раунд: А\nТема: Б\n100. В")
    await world.write(ME, "Ответ: Г")
    assert "вопросов 1" in world.screen(ME).text
    note = tmp_path / "п.txt"
    note.write_bytes("\n200. Д\nОтвет: Е\n".encode("cp1251"))
    await world.send(ME, note)
    await world.press(ME, "Добавить в пак")
    draft = draft_of(world)
    assert not draft.problems() and draft.pack.question_count == 2


async def test_game_text_goes_to_game_first(tmp_path):
    """Пока редактор открыт, ставка в личку всё равно доходит до игры."""
    world, hub = setup(tmp_path)
    await new_pack(world)
    seen = []
    hub.on_text = lambda *a: _done(seen.append(a) or (True, None))
    before = draft_of(world).pack
    await world.write(ME, "300")
    assert seen and draft_of(world).pack is before


async def _done(value):
    return value


@pytest.mark.parametrize("seed", range(6))
async def test_monkey(tmp_path, files, seed):
    """Случайные нажатия и сообщения: ни ошибок, ни битых экранов, ни потерянного пака."""
    rnd = random.Random(seed)
    world, hub = setup(tmp_path)
    await new_pack(world, rnd.choice(["Мини", "Короткий", "Пустой"]))
    texts = ["да", "5", "100 50", "+ а\nб", "0:00-0:01", "Д3", "100. В <&>\nОтвет: О", "0", "200-400", "x" * 4000, "&<" * 900]
    for _ in range(170):
        roll = rnd.random()
        if roll < 0.72:
            screen = world.screen(ME)
            press = [b for b in buttons(screen) if b.callback_data
                     and not re.search("Да, удалить|Для игры|Привести", b.text)]
            await world.click(ME, screen, rnd.choice(press).callback_data)
        elif roll < 0.95:
            await world.write(ME, rnd.choice(texts))
        else:
            await world.send(ME, files["Images"], rnd.choice(["photo", "document"]), rnd.choice([None, "подпись"]))
    for draft in world.dispatcher["editor"].drafts.of(ME.id):
        assert parse_xml(to_xml(draft.pack)) == draft.pack
        draft.build(tmp_path / "m.siq")
