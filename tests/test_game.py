import asyncio
import random
from types import SimpleNamespace

import pytest
from aiogram.types import Document

from sibot import tg
from sibot.download import Downloader
from sibot.game import Game, SkipQuestion, StopGame, reading_time
from sibot.hub import Hub
from sibot.pack import PackError

from . import packs
from .crowd import HOST, Crowd, begin, lobby, people, ready, setup
from .packs import question, ref, text
from .world import GROUP, buttons, find, widget

A, B, C = people(3)


async def until(check, seconds: float = 10):
    async with asyncio.timeout(seconds):
        while not (value := check()):
            await asyncio.sleep(0.002)
        return value


def last(world, action: str, chat: int = GROUP):
    """Последнее сообщение чата, где есть кнопка с этим действием."""
    return next((m for (c, _), m in sorted(world.messages.items(), reverse=True)
                 if c == chat and find(m, action)), None)


def said(world, piece: str) -> bool:
    return any(piece in t for _, t in world.log)


async def table(tmp_path, *questions, players=(A, B), final=(), host=True, files=None, **settings):
    """Игра «по порядку»: вопросы идут сами, без выбора на табло."""
    world, hub = setup(tmp_path)
    src = packs.pack(tmp_path / "t.siq", list(questions), final=list(final), files=files)
    game = await lobby(world, hub, src, list(players), host, **({"mode": "simple", "look": "cards"} | settings))
    await begin(world, game, HOST if host else players[0])
    world.popups.clear()
    return world, hub, game


async def open_button(world):
    return await until(lambda: (m := last(world, "a")) and "ОТВЕТИТЬ" in buttons(m)[-1].text and m)


async def press(world, user):
    m = await open_button(world)
    await world.click(user, m, find(m, "a")[0])


def pult(world):
    """Виджет ведущего в его личке."""
    return next((m for (c, _), m in sorted(world.messages.items(), reverse=True) if c == HOST.id and m.widget), None)


async def judging(world, piece: str = ""):
    """Ждёт, пока на пульте появится ответ игрока и кнопки."""
    return await until(lambda: (m := pult(world)) and (s := widget(m)).get("k") == "j" and ready(s["st"])
                       and piece in s["st"] and m)


async def judge(world, index: int, piece: str = ""):
    """0 — верно, 1 — неверно, 2 — половина, 3 — ×2, 4 — без штрафа."""
    m = await judging(world, piece)
    await world.tap(HOST, m, f"j:{(1, -1, 0.5, 2, 0)[index]}")
    assert world.answered


def host_buttons(world, chat: int = GROUP) -> list[str]:
    """Кнопки ведущего, которые видны в чате."""
    return [d for (c, _), m in world.messages.items() if c == chat for a in ("j", "e", "f", "go", "stop!", "pause")
            for d in find(m, a)]


async def test_first_press_wins_and_wrong_answer_reopens(tmp_path):
    world, hub, game = await table(tmp_path, question(100, text("Вопрос"), "Омела"))
    m = await open_button(world)
    data = find(m, "a")[0]
    await world.click(B, m, data)
    await world.click(A, m, data)
    assert not world.popups
    await until(lambda: said(world, "Отвечает Игрок&1"))
    await world.write(A, "Омела", GROUP)  # чужой ответ не считается
    await world.write(B, "Мимоза", GROUP)
    await judge(world, 1)
    await until(lambda: game.players[B.id].score == -100)
    await until(lambda: said(world, "Кто ещё ответит?"))
    await press(world, B)
    assert not world.popups and not game.stage.future.done()  # второй раз нельзя, и бот молчит
    await press(world, A)
    await until(lambda: said(world, "Отвечает Игрок&0"))
    await world.write(A, "омела", GROUP)
    await judge(world, 2)
    await until(lambda: game.status == "over")
    assert (game.players[A.id].score, game.players[B.id].score) == (50, -100)
    # Правильный ответ до вердикта видел только ведущий.
    group = [t for c, t in world.log if c == GROUP]
    assert "Омела" not in "".join(group[:next(i for i, t in enumerate(group) if "💡" in t)])
    assert any(c == HOST.id and "Омела" in t for c, t in world.log)


async def test_button_opens_after_media_and_false_start_blocks(tmp_path, monkeypatch):
    monkeypatch.setattr(Game, "TIME_SCALE", 0.15)
    files = packs.media(tmp_path / "m")
    q = question(100, ref("audio", "a.mp3", wait=False) + text("Что звучит?"), "Синус")
    world, hub, game = await table(tmp_path, q, files=files, false_start=3)
    m = await until(lambda: last(world, "a"))
    assert m.voice and m.caption and "Рано" in buttons(m)[-1].text
    shown = asyncio.get_running_loop().time()
    await world.click(A, m, find(m, "a")[0])
    m = await open_button(world)
    assert asyncio.get_running_loop().time() - shown >= 2 * 0.15 * 0.8  # запись длится 2 с
    await world.click(A, m, find(m, "a")[0])
    assert all("Фальстарт" in t for _, t in world.popups) and len(world.popups) == 2 and not said(world, "Отвечает")
    await world.click(B, m, find(m, "a")[0])
    await until(lambda: said(world, "Отвечает Игрок&1"))
    game.task.cancel()


async def test_early_false_start_is_not_forgiven(tmp_path, monkeypatch):
    """Штраф считается с открытия кнопки, даже если нажали задолго до него, а потом проходит."""
    monkeypatch.setattr(Game, "TIME_SCALE", 0.06)
    world, hub, game = await table(tmp_path, question(100, text("слово " * 40), "О"), false_start=3)  # читаем 15 с
    m = await until(lambda: last(world, "a"))
    await world.click(A, m, find(m, "a")[0])
    assert "на 3 с позже" in world.popups[-1][1]
    m = await open_button(world)
    await world.click(A, m, find(m, "a")[0])
    assert "Подожди" in world.popups[-1][1] and not said(world, "Отвечает")
    await asyncio.sleep(3.2 * 0.06)
    await world.click(A, m, find(m, "a")[0])
    await until(lambda: said(world, "Отвечает Игрок&0"))
    game.task.cancel()


@pytest.mark.parametrize("image, chars, seconds", [
    (False, 0, 3), (False, 40, 3), (False, 90, 6), (False, 999, 15), (True, 0, 6), (True, 90, 9), (True, 999, 15)])
def test_reading_time(image, chars, seconds):
    content = [SimpleNamespace(type="text")] + [SimpleNamespace(type="image")] * image
    assert reading_time(SimpleNamespace(content=content), chars) == seconds


@pytest.mark.parametrize("kind, name", [("video", "v.webm"), ("image", "Ответ Омела.png"), ("audio", "a.mp3")])
async def test_buttons_never_move(tmp_path, monkeypatch, kind, name):
    """От показа вопроса до ответа, и после чужой ошибки, таймер, «Пас» и «Ответить» стоят на своих местах."""
    monkeypatch.setattr(Game, "TIME_SCALE", 0.06)
    q = question(100, ref(kind, name) + text("Что это?"), "О")
    world, hub, game = await table(tmp_path, q, files=packs.media(tmp_path / "m"))
    seen, check = [], world._markup

    def spy(markup):
        rows = [[b.text for b in row] for row in markup.inline_keyboard] if hasattr(markup, "inline_keyboard") else []
        if any("Пас" in t for row in rows for t in row):
            seen.append(rows)
        check(markup)
    world._markup = spy
    await press(world, A)
    await world.write(A, "мимо", GROUP)
    await judge(world, 1)
    await open_button(world)
    seen_before = len(seen)
    await until(lambda: any("⏱ 1 с" in r[0][0] for r in seen[seen_before:]))
    assert {r[1][0] for r in seen} == {"⏳ Кнопка появится здесь", "🔴 ОТВЕТИТЬ"}
    for top, bottom in seen:
        assert len(top) == 2 and top[0].startswith("⏱") and top[1].startswith("🙈 Пас")
        assert bottom in (["⏳ Кнопка появится здесь"], ["🔴 ОТВЕТИТЬ"])
    game.task.cancel()


async def test_countdown_marks(tmp_path, monkeypatch):
    """В конце идут 2 и 1, а если Телеграм попросил подождать — до конца игры только редкий шаг."""
    world, hub = setup(tmp_path)
    game = Game(hub, GROUP)

    async def marks(seconds, limit_at=None, **kwargs):
        seen = []

        def tick(left):
            seen.append(left)
            hub.tg.limits += left == limit_at
        with game.open_stage() as stage:
            await game.countdown(stage, seconds, tick, **kwargs)
        return seen
    assert await marks(15, last=2) == [10, 5, 2, 1]
    assert await marks(6, step=10, last=2) == [2, 1]
    assert await marks(25, step=10, last=2) == [20, 10, 2, 1]
    assert await marks(30) == [25, 20, 15, 10, 5]
    monkeypatch.setattr(tg, "MINUTE", 60)
    for _ in range(tg.SPARE - 1):
        await game.send("В")
    assert await marks(3, last=2) == [2, 1]
    await game.send("В")
    assert await marks(15, last=2) == []  # группа у лимита: таймер молчит, остальное работает
    monkeypatch.setattr(tg, "MINUTE", 0)
    assert await marks(15, limit_at=2, last=2) == [10, 5, 2]
    assert await marks(15, last=2) == [10, 5]


async def test_pass_counter(tmp_path, monkeypatch):
    """На кнопке видно, сколько игроков спасовало; повторное нажатие не считается."""
    monkeypatch.setattr(Game, "TIME_SCALE", 0.06)
    world, hub, game = await table(tmp_path, question(100, text("В"), "О"), players=(A, B, C))
    m = await open_button(world)
    passes = lambda: next((b.text for b in buttons(last(world, "p") or m) if "Пас" in b.text), "")  # noqa: E731
    assert passes() == "🙈 Пас"
    for user in (A, A, B):
        await world.click(user, m, find(m, "p")[0])
    await until(lambda: passes() == "🙈 Пас · 2")
    await world.click(A, m, find(m, "a")[0])  # после паса ответить нельзя
    assert "спасовал" in world.popups[-1][1] and not game.stage.future.done()
    await world.click(C, m, find(m, "a")[0])
    await until(lambda: said(world, "Отвечает Игрок&2"))
    game.task.cancel()


async def test_pass_lasts_until_the_end_of_question(tmp_path, monkeypatch):
    """Чужая ошибка пас не отменяет, а если остались только спасовавшие, вопрос сразу закончен."""
    monkeypatch.setattr(Game, "TIME_SCALE", 0.06)
    world, hub, game = await table(tmp_path, question(100, text("В"), "О"), players=(A, B, C))
    m = await open_button(world)
    await world.click(A, m, find(m, "p")[0])
    for user, more in ((B, True), (C, False)):
        await press(world, user)
        await world.write(user, "мимо", GROUP)
        await judge(world, 1)
        await until(lambda: game.players[user.id].wrong == 1)
        if more:
            m = await open_button(world)
            await world.click(A, m, find(m, "a")[0])
            assert "спасовал" in world.popups[-1][1] and not said(world, "Отвечает Игрок&0")
    await until(lambda: said(world, "💡"), 0.5)  # не ждём A ещё 15 с
    assert sum("Кто ещё ответит?" in t for _, t in world.log) and not said(world, "Отвечает Игрок&0")
    game.task.cancel()


async def test_answer_button_is_hidden_until_open(tmp_path, monkeypatch):
    """По умолчанию, пока рано, видны только время и «Пас»; спасовать можно и заранее."""
    monkeypatch.setattr(Game, "TIME_SCALE", 0.06)
    world, hub, game = await table(tmp_path, question(100, text("слово " * 40), "О"))
    m = await until(lambda: last(world, "p"))
    rows = lambda: [[b.text for b in row] for row in m.reply_markup.inline_keyboard]  # noqa: E731
    assert rows() in [[[timer, "🙈 Пас"], ["⏳ Кнопка появится здесь"]] for timer in ("⏱", "⏱ 15 с")]
    await world.click(A, m, buttons(m)[-1].callback_data)  # на заглушку жать можно, штрафа нет
    assert not world.popups
    await world.click(A, m, find(m, "p")[0])
    await world.click(B, m, find(m, "p")[0].replace(":p:", ":a:"))  # подделанное раннее нажатие
    assert not game.stage.future.done()
    m = await open_button(world)
    assert rows() == [["⏱ 15 с", "🙈 Пас · 1"], ["🔴 ОТВЕТИТЬ"]]
    await world.click(B, m, find(m, "a")[0])
    await until(lambda: said(world, "Отвечает Игрок&1"))
    game.task.cancel()


async def test_media_is_converted_and_names_do_not_spoil(tmp_path):
    files = packs.media(tmp_path / "m")
    items = ref("image", "Ответ Омела.png") + ref("video", "v.webm") + ref("image", "нет.png") + text("Что это?")
    world, hub, game = await table(tmp_path, question(100, items, "О", answer=ref("image", "Ответ Омела.png")), files=files)
    assert game.pack.failed == ["нет.png"]
    kinds = {m.kind: game.pack.path(m) for m in game.pack.media.values()}
    assert set(kinds) == {"photo", "video"}
    assert kinds["photo"].suffix == ".jpg" and kinds["video"].suffix == ".mp4"
    await until(lambda: game.status == "over")
    assert said(world, "файла в паке нет")
    assert world.names and not any("Омела" in n for n in world.names)
    assert world.uploads == 2  # второй показ картинки — уже по file_id


async def test_point_answer(tmp_path):
    files = packs.media(tmp_path / "m")
    params = '<param name="answerType">point</param><param name="answerDeviation">0.05</param>'
    q = question(300, ref("image", "Ответ Омела.png"), "0.52,0.55,2", params=params)
    world, hub, game = await table(tmp_path, q, files=files)
    await press(world, A)
    await until(lambda: said(world, "Напиши клетку"))
    await world.write(A, "где-то в центре", GROUP)
    assert not game.stage.future.done()
    await world.write(A, "л6", GROUP)
    await until(lambda: game.status == "over")
    assert game.players[A.id].score == 300
    assert {"grid.jpg", "answer.jpg"} <= set(world.names)


async def test_select_and_number(tmp_path):
    options = "".join(f'<param name="{k}" type="content">{text(v)}</param>' for k, v in (("A", "раз"), ("B", "два")))
    select = '<param name="answerType">select</param>' + f'<param name="answerOptions" type="group">{options}</param>'
    number = '<param name="answerType">number</param><param name="answerDeviation">5</param>'
    world, hub, game = await table(
        tmp_path, question(100, text("Выбор"), "B", params=select), question(200, text("Сколько?"), "50", params=number))
    await press(world, A)
    m = await until(lambda: last(world, "o"))
    await world.click(B, m, find(m, "o")[1])  # выбирает только ответивший
    await world.click(A, m, find(m, "o")[0])
    await until(lambda: game.players[A.id].score == -100)
    await press(world, B)
    m = await until(lambda: (m := last(world, "o")) and len(find(m, "o")) == 1 and m)  # неверный вариант убран
    await world.click(B, m, find(m, "o")[0])
    await until(lambda: said(world, "Сколько?"))
    await press(world, A)
    await until(lambda: said(world, "Напиши число"))
    await world.write(A, "53", GROUP)
    await until(lambda: game.status == "over")
    assert (game.players[A.id].score, game.players[B.id].score) == (100, 100)


async def test_oral_game_needs_no_typing(tmp_path):
    files = packs.media(tmp_path / "m")
    point = '<param name="answerType">point</param><param name="answerDeviation">0.05</param>'
    number = '<param name="answerType">number</param><param name="answerDeviation">5</param>'
    options = "".join(f'<param name="{k}" type="content">{text(v)}</param>' for k, v in (("A", "раз"), ("B", "два")))
    select = '<param name="answerType">select</param>' + f'<param name="answerOptions" type="group">{options}</param>'
    world, hub, game = await table(
        tmp_path, question(100, text("Слово"), "Омела"),
        question(200, ref("image", "Ответ Омела.png"), "0.52,0.55,2", params=point),
        question(300, text("Сколько?"), "50", params=number), question(400, text("Выбор"), "B", params=select),
        players=(A,), files=files, oral=True)
    for price, answer in ((100, "Омела"), (200, "Л6"), (300, "50 (± 5)")):
        before = game.players[A.id].score
        await press(world, A)
        await judging(world, "вслух")
        assert said(world, "— вслух!") and not host_buttons(world)
        await world.write(A, "болтовня в чате", GROUP)  # не ответ
        assert not game.stage.future.done()
        assert any(c == HOST.id and answer in t for c, t in world.log)
        await judge(world, 0)
        await until(lambda: game.players[A.id].score == before + price)
    await press(world, A)
    m = await until(lambda: last(world, "o"))
    await world.click(HOST, m, find(m, "o")[1])  # вариант со слов игрока жмёт ведущий
    await until(lambda: game.status == "over")
    assert game.players[A.id].score == 1000
    assert not world.forced and not said(world, "болтовня в чате»")


async def test_oral_button_in_lobby(tmp_path):
    world, hub = setup(tmp_path)
    game = await lobby(world, hub, packs.pack(tmp_path / "t.siq", [question(100, text("В"), "О")]), [A])
    view = lambda: world.messages[GROUP, game.lobby_message]  # noqa: E731
    data = next(d for d in find(view(), "set") if d.endswith(":oral"))
    await world.click(A, view(), data)  # правила при живом ведущем меняет только он
    assert not game.settings["oral"] and "ведущий" in world.popups[-1][1]
    await world.click(HOST, view(), data)
    assert game.settings["oral"] and "вслух" in view().text and game.oral
    game.auto, game.host = True, None
    await hub.refresh(game)
    assert not game.oral and "Без ведущего устная игра не работает" in view().text
    assert not find(view(), "set")  # и кнопок правил без ведущего нет


async def test_button_spam_is_silent(tmp_path):
    world, hub, game = await table(tmp_path, question(100, text("Вопрос"), "Омела"))
    m = await open_button(world)
    for _ in range(3):
        await world.click(C, m, find(m, "a")[0])
    assert [u for u, _ in world.popups] == [C.id]  # зрителю одна подсказка про /join
    world.popups.clear()
    for user in (A, B, A, B):
        await world.click(user, m, find(m, "a")[0])
    await until(lambda: said(world, "Отвечает Игрок&0"))
    await world.write(A, "Омела", GROUP)
    m = await judging(world)
    assert not host_buttons(world)
    for user in (A, B):  # чужой запрос с подделанными данными: бот отвечает виджету, но не засчитывает
        await world.tap(user, m, "j:1")
    await world.tap(HOST, m, "чушь")
    await world.tap(HOST, m, "j:чушь")
    assert len(world.answered) == 4
    assert not world.popups and game.players[A.id].score == 0
    await judge(world, 0)
    await until(lambda: game.players[A.id].score == 100)


@pytest.mark.parametrize("no_rich,setting", [(False, True), (True, True), (False, False)])
async def test_cards_and_plain_fallback(tmp_path, no_rich, setting):
    world, hub = setup(tmp_path)
    world.no_rich = no_rich
    src = packs.pack(tmp_path / "t.siq", [question(100, text("Раз &lt;два&gt;\nтри"), "О"), question(200, text("Ещё"), "О")])
    game = await lobby(world, hub, src, [A, B], look="cards" if setting else "plain")
    await begin(world, game, HOST)
    m = await until(lambda: last(world, "q"))
    assert "Выбирает" in m.text and "Игрок&0" in m.text
    await world.click(HOST, m, find(m, "q")[0])
    await open_button(world)
    assert said(world, "Раз <два>\nтри")
    await world.write(A, "/score", GROUP)
    game.stop_with(StopGame())
    await game.task
    assert said(world, "Игра окончена") and said(world, "Счёт")
    question_raw = next(r for (chat, _), r in world.raw.items() if chat == GROUP and "Раз" in r)
    assert ("<blockquote>" in question_raw) == (setting and not no_rich)


@pytest.mark.parametrize("no_photo", [False, True])
async def test_tv_look(tmp_path, no_photo):
    world, hub = setup(tmp_path)
    world.no_photo = no_photo
    src = packs.pack(tmp_path / "t.siq", [question(100, text("Первый вопрос"), "О"),
                                          question(200, text("Смотри https://example.com"), "О")])
    game = await lobby(world, hub, src, [A, B])
    assert game.settings["look"] == "tv"
    await begin(world, game, HOST)
    m = await until(lambda: last(world, "q"))
    assert bool(m.photo) != no_photo and "Выбирает" in (m.caption or m.text)
    await world.click(HOST, m, find(m, "q")[0])
    m = await open_button(world)
    assert bool(m.photo) != no_photo and "100" in (m.caption or m.text)
    assert said(world, "Первый вопрос") or not no_photo
    await press(world, A)
    await until(lambda: said(world, "Отвечает Игрок&0"))
    await world.write(A, "О", GROUP)
    await judge(world, 0)
    m = await until(lambda: last(world, "q"))
    await world.click(HOST, m, find(m, "q")[0])
    m = await until(lambda: (m := last(world, "a")) and "example.com" in (m.text or "") and m)
    assert not m.photo  # ссылку на картинке не нажать
    game.stop_with(StopGame())
    await game.task
    assert said(world, "Игра окончена") and ("tv.jpg" in world.names) != no_photo


@pytest.mark.parametrize("words,drawn", [("Что это?", True), ("Ы" * 60, False), ("https://example.com", False)])
async def test_picture_questions_on_screen(tmp_path, words, drawn):
    files = packs.media(tmp_path / "m")
    q = question(100, ref("image", "Ответ Омела.png", False) + text(words), "Омела")
    world, hub, game = await table(tmp_path, q, files=files, look="tv")
    m = await open_button(world)
    assert m.photo and "100" in m.caption and (words in m.caption) != drawn
    assert world.names.count("tv.jpg") == 2  # заставка раунда и вопрос
    await press(world, A)
    await world.write(A, "Омела", GROUP)
    await judge(world, 0)
    await game.task
    assert game.players[A.id].score == 100


async def test_solo_test_mode(tmp_path):
    world, hub = setup(tmp_path)
    src = packs.pack(tmp_path / "t.siq", [question(100, text("В"), "О"), question(200, text("К"), "О", "secret"),
                                          question(300, text("С"), "О", "stake")], final=[question(0, text("Ф"), "О")])
    game = await lobby(world, hub, src, [], mode="simple")
    view = lambda: world.messages[GROUP, game.lobby_message]  # noqa: E731
    await world.click(HOST, view(), find(view(), "join")[0])
    assert not game.players and "Тест в одиночку" in world.popups[-1][1]
    await world.click(HOST, view(), find(view(), "view")[-1])
    toggle = next(d for d in find(view(), "set") if d.endswith(":solo"))
    await world.click(HOST, view(), toggle)
    await world.write(HOST, "/join", GROUP)
    assert list(game.players) == [HOST.id] and game.host
    await world.click(HOST, view(), toggle)
    assert not game.players  # тест выключили
    await world.click(HOST, view(), toggle)
    await world.write(HOST, "/join", GROUP)
    await world.click(HOST, view(), find(view(), "view")[-1])
    await begin(world, game, HOST)
    await press(world, HOST)
    await until(lambda: said(world, "Отвечает"))
    await world.write(HOST, "О", GROUP)
    await judge(world, 0)
    await until(lambda: game.players[HOST.id].score >= 100)
    await Crowd(world, hub, []).drive(game)  # остальное доигрывается по таймерам
    await game.task
    assert len(game.played) == 4 and not said(world, "не так")


@pytest.mark.parametrize("reason", ["no_widgets", "setting", "switch"])
async def test_plain_pult(tmp_path, reason):
    """Виджета нет или его не видно — у ведущего те же кнопки обычным сообщением, но тоже только в личке."""
    world, hub = setup(tmp_path)
    world.no_widgets = reason == "no_widgets"
    src = packs.pack(tmp_path / "t.siq", [question(100, text("В"), "Омела")])
    game = await lobby(world, hub, src, [A, B], mode="simple", look="cards", pult="plain" if reason == "setting" else "widget")
    await begin(world, game, HOST)
    assert bool(pult(world)) == (reason == "switch")
    await press(world, A)
    await until(lambda: said(world, "Отвечает Игрок&0"))
    await world.write(A, "омела", GROUP)
    if reason == "switch":
        m = await judging(world)
        await world.click(HOST, m, find(m, "plain")[0])
        assert not pult(world)
    m = await until(lambda: (m := last(world, "j", HOST.id)) and ready(m.text.splitlines()[-1]) and m)
    assert "Омела" in m.text and not host_buttons(world) and last(world, "pause", HOST.id)
    await world.click(HOST, m, find(m, "j")[0])
    await game.task
    assert game.players[A.id].score == 100


async def test_judging_in_group_when_host_blocked_bot(tmp_path):
    world, hub, game = await table(tmp_path, question(100, text("В"), "О"), question(200, text("Ещё"), "О"), pult="plain")
    await open_button(world)
    world.opened.discard(HOST.id)
    game.stop_with(SkipQuestion())
    await until(lambda: said(world, "Ещё"))
    await press(world, A)
    await until(lambda: said(world, "Отвечает"))
    await world.write(A, "О", GROUP)
    m = await until(lambda: last(world, "j"))
    await world.click(A, m, find(m, "j")[0])
    assert not game.stage.future.done()
    await world.click(HOST, m, find(m, "j")[0])
    await game.task
    assert game.players[A.id].score == 200


async def test_timers_and_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(Game, "TIME_SCALE", 0.05)
    world, hub, game = await table(tmp_path, question(100, text("слово " * 40), "О"), question(200, text("Второй"), "О"),
                                   think=15, answer=15, false_start=3)
    seen: list[str] = []

    def watch(piece: str) -> bool:
        for (c, _), m in list(world.messages.items()):
            if c == GROUP:
                seen.extend(b.text for b in buttons(m) if not seen or b.text != seen[-1])
        return any(piece in t for t in seen)
    await until(lambda: watch("ОТВЕТИТЬ"))
    assert "⏳ Рано…" in seen and "⏱ 2 с" in seen
    seen.clear()
    await until(lambda: watch("⏱ 2 с"))
    assert {"⏱ 15 с", "⏱ 10 с", "⏱ 5 с"} <= set(seen) and {t for t in seen if "ОТВЕТ" in t} == {"🔴 ОТВЕТИТЬ"}
    question_id = last(world, "a").message_id
    await press(world, A)
    await until(lambda: watch("Игрок&0 · 5 с"))
    state = widget(pult(world))
    assert state["d"] == 15 and "Отвечает" in state["st"]
    await until(lambda: said(world, "Второй"))
    await until(lambda: (GROUP, question_id) not in world.messages)  # прошлый вопрос убран
    assert not any("💡" in (m.text or "") for (c, _), m in world.messages.items() if c == GROUP)
    await world.write(HOST, "/pause", GROUP)
    await until(lambda: "t" not in widget(pult(world)))  # на паузе время не идёт
    game.stop_with(StopGame())
    await game.task
    await asyncio.gather(*game._background)
    left = [m.text for (c, _), m in world.messages.items() if c == GROUP and m.from_user.is_bot]
    assert any("Игра окончена" in t for t in left) and not any("Второй" in t for t in left)
    assert not pult(world)


async def test_messages_stay_without_cleanup(tmp_path):
    world, hub, game = await table(tmp_path, question(100, text("Первый"), "О"), question(200, text("Второй"), "О"), clean=False)
    await game.task
    left = "".join(m.text for (c, _), m in world.messages.items() if c == GROUP)
    assert "Первый" in left and "Второй" in left and left.count("💡") == 2


@pytest.mark.parametrize("kind", ["widget", "plain"])
async def test_showman_hint_only_for_host(tmp_path, kind):
    q = question(100, text("В"), "О").replace("<params>", "<info><showmanComments>тише</showmanComments></info><params>", 1)
    world, hub, game = await table(tmp_path, q, pult=kind)
    await until(lambda: said(world, "тише"))
    await game.task
    assert {c for c, t in world.log if "тише" in t} == {HOST.id}


async def test_managed_tempo_from_pult(tmp_path):
    world, hub, game = await table(tmp_path, question(100, text("В"), "О"), managed=True)
    m = await until(lambda: (m := pult(world)) and widget(m).get("k") == "go" and m)
    assert not host_buttons(world)
    await world.tap(A, m, "go:")
    assert not game.stage.future.done()
    await world.tap(HOST, m, "go:")
    await game.task


async def test_secret_gives_question_to_other(tmp_path):
    params = '<param name="theme">Коты</param><param name="price" type="numberSet"><numberSet minimum="700" maximum="700"/></param>'
    world, hub, game = await table(tmp_path, question(100, text("Мяу"), "Кот", "secret", params))
    m = await until(lambda: last(world, "p"))
    chooser, other = (A, B) if game.chooser == A.id else (B, A)
    assert len(find(m, "p")) == 1  # себе отдать нельзя
    await world.click(other, m, find(m, "p")[0])
    await world.click(chooser, m, find(m, "p")[0])
    await until(lambda: said(world, "Коты"))
    await until(lambda: game.stage and game.stage.on_text)
    await world.write(other, "кот", GROUP)
    await judge(world, 0)
    await until(lambda: game.status == "over")
    assert game.players[other.id].score == 700


async def test_auction(tmp_path):
    world, hub, game = await table(tmp_path, question(100, text("Лот"), "Да", "stake"))
    game.players[A.id].score = game.players[B.id].score = 1000
    first = await until(lambda: last(world, "b"))
    me, rival = (A, B) if game.chooser == A.id else (B, A)
    assert "s:" in find(first, "b")[0] and not any(d.endswith("pass") for d in find(first, "b"))
    await world.click(me, first, next(d for d in find(first, "b") if d.endswith(":300")))
    m = await until(lambda: (m := last(world, "b")) and m.message_id != first.message_id and m)
    await world.click(rival, m, next(d for d in find(m, "b") if d.endswith(":1000")))
    await until(lambda: said(world, "ставка 1 000"))  # перебить ва-банк нечем
    await until(lambda: game.stage and game.stage.on_text)
    await world.write(rival, "нет", GROUP)
    await judge(world, 1)
    await until(lambda: game.status == "over")
    assert game.players[rival.id].score == 0 and game.players[me.id].score == 1000


async def test_final_is_secret(tmp_path):
    world, hub, game = await table(tmp_path, question(100, text("В"), "О"),
                                   final=[question(0, text("Ф?"), "Да"), question(0, text("Ф?"), "Да")], final_all=False)
    game.players[A.id].score, game.players[B.id].score = 1000, 500
    m = await until(lambda: last(world, "x"))
    assert game.stage and "Игрок&1" in m.text  # темы убирает отстающий
    await world.click(A, m, find(m, "x")[0])
    await world.click(B, m, find(m, "x")[0])
    await until(lambda: said(world, "Ставки!"))
    await until(lambda: game.stage and game.stage.on_text)
    await world.write(A, "5000")
    assert "Ставка — число от 1 до 1 000" in world.log[-1][1]
    await world.write(A, "800")
    await world.write(B, "500")
    await until(lambda: said(world, "Отвечают все!") and game.stage and game.stage.on_text)
    await world.write(A, "секрет-а")
    assert not any(c == GROUP and "секрет-а" in t for c, t in world.log)
    await world.write(B, "секрет-б")
    await judge(world, 0)
    await until(lambda: game.players[B.id].score == 1000)
    await judge(world, 1, "секрет-а")
    await until(lambda: game.status == "over")
    assert game.players[A.id].score == 200


async def final_bets(world, theme: str, bets: dict, answers: dict):
    """Одна тема финала без ведущего: ставки, потом ответы в личке."""
    await until(lambda: any("💰 Тема" in t and theme in t for _, t in world.log))
    for user, bet in bets.items():
        await world.write(user, bet)
    await until(lambda: any("Вопрос — в общем чате" in t and theme in t for _, t in world.log))
    for user, answer in answers.items():
        await world.write(user, answer)


async def test_final_safe_sum_lets_everybody_bet_in_every_theme(tmp_path):
    """Все темы финала подряд: кто поставил всё и проиграл, в следующей теме снова может ставить."""
    world, hub, game = await table(tmp_path, final=[question(0, text("Ф?"), "Да")] * 3, host=False)
    game.players[A.id].score, game.players[B.id].score = 3000, -400
    await final_bets(world, "Ф0", {A: "3000", B: "1000"}, {A: "мимо", B: "мимо"})
    await until(lambda: any("💰 Тема" in t and "Ф1" in t for _, t in world.log))
    assert game.players[A.id].score == 0  # свои очки сгорели
    assert game.players[B.id].score == -400  # а несгораемые в минус не уводят
    await world.write(A, "1001")
    assert "Ставка — число от 1 до 1 000" in world.log[-1][1]
    await final_bets(world, "Ф1", {A: "1000", B: "500"}, {A: "Да", B: "Да"})
    await until(lambda: any("💰 Тема" in t and "Ф2" in t for _, t in world.log))
    assert game.players[A.id].score == 1000 and game.players[B.id].score == 100
    await final_bets(world, "Ф2", {A: "1", B: "1000"}, {A: "мимо", B: "мимо"})
    await until(lambda: game.status == "over")
    assert game.players[A.id].score == 999 and game.players[B.id].score == 0


async def test_final_without_safe_sum(tmp_path):
    """Настройка «нет»: как раньше, с нулём ставка одна — 1, и она сгорает."""
    world, hub, game = await table(tmp_path, final=[question(0, text("Ф?"), "Да")], host=False, final_safe=0)
    game.players[A.id].score = 300
    await final_bets(world, "Ф0", {A: "300"}, {A: "мимо", B: "мимо"})
    await until(lambda: game.status == "over")
    assert game.players[A.id].score == 0 and game.players[B.id].score == -1


async def test_pause_skip_score_and_rights(tmp_path):
    world, hub, game = await table(tmp_path, question(100, text("Первый"), "О"), question(200, text("Второй"), "О"))
    m = await open_button(world)
    await world.write(A, "/pause", GROUP)
    assert not game.paused and said(world, "только ведущий")
    await world.write(HOST, "/pause", GROUP)
    await world.click(A, m, find(m, "a")[0])
    assert not any("Пауза" in t for _, t in world.popups) and not game.stage.future.done()
    await asyncio.sleep(0.3)  # намного дольше таймера кнопки
    assert not said(world, "💡")
    await world.write(HOST, "/pause", GROUP)
    await world.write(HOST, "/skip", GROUP)
    await until(lambda: said(world, "Второй"))
    await world.write(HOST, "/pause", GROUP)
    await world.write(HOST, "/panel")
    panel = last(world, "score", HOST.id)
    await world.click(HOST, panel, find(panel, "score")[0])
    chosen = last(world, "score!", HOST.id)
    await world.click(HOST, chosen, next(d for d in find(chosen, "score!") if d.endswith(str(A.id))))
    await world.write(HOST, "+300")
    assert game.players[A.id].score == 300
    await world.write(HOST, "/stop", GROUP)
    assert not host_buttons(world)
    m = last(world, "stop!", HOST.id)
    await world.click(A, m, find(m, "stop!")[0])
    assert game.status == "running"
    await world.click(HOST, m, find(m, "stop!")[0])
    await until(lambda: game.status == "over")


async def test_back_from_host_menus(tmp_path):
    """«← Назад» убирает списки игроков и отменяет правку счёта, пульт остаётся. На паузе тоже."""
    world, hub, game = await table(tmp_path, question(100, text("В"), "О"))
    await world.write(HOST, "/pause", GROUP)
    await world.write(HOST, "/panel")
    panel = last(world, "score", HOST.id)
    for action in ("score", "turn", "kick"):
        await world.click(HOST, panel, find(panel, action)[0])
        menu = last(world, f"{action}!", HOST.id)
        assert buttons(menu)[-1].text == "← Назад"
        await world.click(HOST, menu, buttons(menu)[-1].callback_data)
        assert last(world, f"{action}!", HOST.id) is None and last(world, "score", HOST.id) is panel

    async def pick(player):
        await world.click(HOST, panel, find(panel, "score")[0])
        menu = last(world, "score!", HOST.id)
        await world.click(HOST, menu, next(d for d in find(menu, "score!") if d.endswith(str(player.id))))
        return last(world, "noscore", HOST.id)
    old, ask = await pick(A), await pick(B)
    await world.click(HOST, old, find(old, "noscore")[0])  # старая кнопка новую правку не отменяет
    assert game.editing == (HOST.id, B.id)
    await world.click(HOST, ask, find(ask, "noscore")[0])
    await world.write(HOST, "+300")
    assert game.editing is None and {p.score for p in game.players.values()} == {0} and len(game.players) == 2
    await world.write(HOST, "/stop", GROUP)
    m = last(world, "stop!", HOST.id)
    await world.click(HOST, m, find(m, "stop!")[0])
    await until(lambda: game.status == "over")


async def test_group_without_commands(tmp_path):
    """Игру начинают, входят в неё, смотрят счёт и заканчивают кнопками."""
    world, hub, game = await table(tmp_path, question(100, text("В"), "О"), question(200, text("Ещё"), "О"), players=(A,))
    intro = await until(lambda: next((m for (c, _), m in world.messages.items() if c == GROUP and "Раунд 1" in (m.text or "")), None))
    data = {b.text: b.callback_data for b in buttons(intro)}
    await world.click(B, intro, data["🙋 Войти"])
    assert set(game.players) == {A.id, B.id}
    await world.click(B, intro, data["🏆 Счёт"])
    assert B.first_name in world.popups[-1][1]
    await world.click(HOST, intro, data["🎛 Пульт"])
    assert "в личке" in world.popups[-1][1]
    started = world.messages[GROUP, game.lobby_message]
    await world.click(B, started, find(started, "leave")[0])
    assert set(game.players) == {A.id}
    await world.write(HOST, "/panel")
    await world.write(HOST, "/stop", GROUP)
    m = last(world, "nohost", HOST.id)
    await world.click(A, m, find(m, "nohost")[0])
    assert game.host
    await world.click(HOST, m, find(m, "nohost")[0])
    assert game.auto and game.host is None and last(world, "nohost", HOST.id) is None
    game.stop_with(StopGame())
    await until(lambda: game.status == "over")
    over = await until(lambda: last(world, "new"))
    await world.click(B, over, find(over, "new")[0])
    assert hub.games[GROUP] is not game and hub.games[GROUP].status == "lobby"
    del hub.games[GROUP]
    await world.write(B, "/start game", GROUP)  # так Телеграм открывает группу, выбранную по «🎲 Играть»
    assert hub.games[GROUP].status == "lobby"


async def test_lobby_belongs_to_host(tmp_path):
    """Со старого экрана лобби игрок не включит «Без ведущего», не сменит правила и не начнёт игру."""
    world, hub = setup(tmp_path)
    game = await lobby(world, hub, packs.pack(tmp_path / "t.siq", [question(100, text("В"), "О")]), [A])
    view, before = world.messages[GROUP, game.lobby_message], dict(game.settings)
    for user in (A, C):
        for action in ("auto:", "set:mode", "start:", "unhost:"):
            await world.click(user, view, f"c:{game.id}:{action}")
    await world.click(HOST, view, f"c:{game.id}:auto:")  # ведущий есть — «Без ведущего» не включается и у него
    assert game.status == "lobby" and not game.auto and game.is_host(HOST.id) and game.settings == before
    await begin(world, game, HOST)
    game.task.cancel()


async def test_only_host_changes_rules(tmp_path, monkeypatch):
    """Админ группы правила не меняет; без ведущего их не меняет никто, и они стандартные."""
    world, hub = setup(tmp_path)
    game = await lobby(world, hub, packs.pack(tmp_path / "t.siq", [question(100, text("В"), "О")]), [A])
    view, default = lambda: world.messages[GROUP, game.lobby_message], dict(Game(hub, GROUP).settings)

    async def boss(*_):
        return True
    monkeypatch.setattr(hub, "is_boss", boss)
    for arg in ("set:mode", "set:oral", "view:settings"):
        await world.click(A, view(), f"c:{game.id}:{arg}")
    assert game.settings == default and game.view == "main" and "только ведущий" in world.popups[-1][1]
    await world.click(HOST, view(), f"c:{game.id}:set:mode")
    assert game.settings != default
    await world.click(HOST, view(), find(view(), "unhost")[0])
    assert game.host is None and game.settings == default
    assert not find(view(), "set") and "⚙️ Правила" not in [b.text for b in buttons(view())]
    for user in (A, HOST):
        await world.click(user, view(), f"c:{game.id}:set:mode")
    assert game.settings == default and "стандартные" in world.popups[-1][1]


async def test_leaving_does_not_reset_score(tmp_path):
    """Вышел с минусом и вернулся — минус на месте, в том числе после перезапуска бота."""
    world, hub, game = await table(tmp_path, question(100, text("В"), "О"))
    await open_button(world)
    game.players[A.id].score = -500
    await world.write(A, "/leave", GROUP)
    assert A.id not in game.players
    copy = Game.restore(hub, game.dump())
    assert copy.gone[A.id].score == -500
    await world.write(A, "/join", GROUP)
    assert game.players[A.id].score == -500 and not game.gone
    game.task.cancel()


async def test_gone_chooser_loses_the_turn(tmp_path):
    world, hub, game = await table(tmp_path, question(100, text("Раз"), "О"), question(200, text("Два"), "О"), mode="classic")
    m = await until(lambda: last(world, "q"))
    game.chooser = A.id
    await world.write(A, "/leave", GROUP)
    assert game.chooser == B.id
    await until(lambda: said(world, "Теперь выбирает Игрок&1"))
    await world.click(A, m, find(m, "q")[0])
    assert not game.played
    await world.click(B, m, find(m, "q")[0])
    await until(lambda: game.played)
    game.task.cancel()


async def test_double_next_round_skips_one(tmp_path, monkeypatch):
    """Второе нажатие «След. раунд» в перерыве не роняет игру и не съедает ещё один раунд."""
    monkeypatch.setattr(Game, "TIME_SCALE", 0.05)
    world, hub, game = await table(tmp_path, question(100, text("В"), "О"), final=[question(0, text("Ф?"), "Да")])
    game.players[A.id].score = 500
    await open_button(world)
    await world.write(HOST, "/next", GROUP)
    await until(lambda: said(world, "Счёт после раунда"))
    await world.write(HOST, "/next", GROUP)
    await until(lambda: said(world, "Ставки!"))
    assert game.status == "running" and not said(world, "сломалось")
    game.task.cancel()


async def test_forgotten_score_edit_does_not_eat_the_stake(tmp_path):
    world, hub, game = await table(tmp_path, final=[question(0, text("Ф?"), "Да")], host=False)
    game.players[A.id].score = game.players[B.id].score = 1000
    game.editing = (A.id, B.id)  # открыл правку счёта и забыл
    await until(lambda: said(world, "Ставки!") and game.stage and game.stage.on_text)
    await world.write(A, "300")
    assert game.players[B.id].score == 1000 and any("Принято: 300" in t for _, t in world.log)
    game.task.cancel()


async def test_everybody_passes(tmp_path):
    world, hub, game = await table(tmp_path, question(100, text("В"), "О"))
    m = await until(lambda: last(world, "a"))
    for user in (A, B):
        await world.click(user, m, find(m, "p")[0])
    await until(lambda: said(world, "💡"))
    assert not said(world, "Отвечает")
    game.task.cancel()


async def test_restart_restores_game(tmp_path):
    world, hub, game = await table(tmp_path, question(100, text("Один"), "О"), question(200, text("Два"), "О"))
    game.players[B.id].score = 900
    await until(lambda: said(world, "Два"))
    await hub.shutdown()
    again = Hub(world.bot, "test_bot", hub.library, tmp_path / "data")
    world.dispatcher["hub"] = again
    await again.announce_restored()
    copy = again.games[GROUP]
    assert copy.players[B.id].score == 900 and copy.is_host(HOST.id) and len(copy.played) == 1
    m = last(world, "go")
    await world.click(HOST, m, find(m, "go")[0])
    await until(lambda: copy.status == "over")
    assert not list((tmp_path / "data" / "games").glob("*.json"))


async def test_leaving_host_and_migration(tmp_path):
    world, hub, game = await table(tmp_path, question(100, text("Один"), "Омела"), question(200, text("Два"), "О"))
    await press(world, A)
    await until(lambda: said(world, "Отвечает Игрок&0"))
    await world.write(A, "омела", GROUP)
    await judging(world)
    await world.write(HOST, "/nohost", GROUP)
    await until(lambda: game.auto and said(world, "Два"))
    hub.migrate(GROUP, -1002)
    assert hub.games[-1002] is game
    await until(lambda: game.status == "over")
    assert world.log[-1][0] == -1002


async def test_big_pack_without_keys_explains(tmp_path):
    world, hub = setup(tmp_path)
    world.dispatcher["downloader"] = Downloader(world.bot, tmp_path)
    message = world._message(GROUP, HOST, document=Document(file_id="x", file_unique_id="x", file_size=34_000_000))
    with pytest.raises(PackError, match="Яндекс Диск"):
        await Downloader(world.bot, tmp_path).fetch(message, tmp_path / "x")


@pytest.mark.parametrize("mode", ["classic", "simple", "quiz", "turns"])
@pytest.mark.parametrize("host", [True, False])
async def test_full_random_game(tmp_path, mode, host):
    random.seed(f"{mode}{host}")
    files = packs.media(tmp_path / "m")
    point = '<param name="answerType">point</param><param name="answerDeviation">0.05</param>'
    kinds = ["", "stake", "secret", "noRisk", "forAll", "stakeAll", "secretNoQuestion"]
    round_one = [question(100 * i, ref("video", "v.webm", False) + text("Что?"), "да", k) for i, k in enumerate(kinds, 1)]
    round_two = [question(100, ref("image", "Ответ Омела.png"), "0.5,0.5,2", params=point),
                 question(0, text("длинный " * 400), "12")] + [question(5, text(f"№{i}"), "да") for i in range(120)]
    world, hub = setup(tmp_path, flaky=0.05)
    src = packs.pack(tmp_path / "t.siq", round_one, round_two, final=[question(0, text("Ф"), "да")] * 3, files=files)
    crowd = people(3)
    pult_kind = "plain" if mode in ("simple", "turns") else "widget"
    game = await lobby(world, hub, src, crowd, host, mode=mode, buttons=random.choice(["first", "random"]), pult=pult_kind)
    await begin(world, game, HOST if host else crowd[0])
    await Crowd(world, hub, crowd).drive(game)
    assert len({p for p in game.played if p[0] < 2}) == 129
    assert not said(world, "сломалось") and not said(world, "не так")
    assert "Игра окончена" in world.log[-1][1]
    await asyncio.gather(*game._background)
    mine = [m for (c, _), m in world.messages.items() if c == GROUP and m.from_user.is_bot]
    assert len(mine) <= 6, [m.text or m.caption for m in mine]  # лобби и итоги, остальное убрано
    assert not host_buttons(world)
