"""Владелец, админы и остальные: кто достаёт до паков и кто их удаляет."""
from aiogram.types import User

from sibot.__main__ import greet
from sibot.access import ADMIN as ADMIN_MENU, ASK, EDITOR, PACKS, PANEL, PLAY, RULES, UPDATE, Access

from . import packs
from .crowd import HOST, lobby, people, setup
from .packs import question, text
from .world import GROUP, buttons, find

OWNER = User(id=900, is_bot=False, first_name="Хозяин")
ADMIN = User(id=901, is_bot=False, first_name="Аня <b>", username="anya")
GUEST = User(id=902, is_bot=False, first_name="Гость")


def owned(tmp_path):
    world, hub = setup(tmp_path)
    hub.access = Access(tmp_path / "data", OWNER.id)
    world.opened |= {OWNER.id, ADMIN.id, GUEST.id}
    return world, hub, packs.pack(tmp_path / "t.siq", [question(100, text("В"), "О")])


def heard(world, user) -> str:
    return [t for c, t in world.log if c == user.id][-1]


async def accept(world):
    await world.write(ADMIN, "/admin")
    await world.press(OWNER, "Принять")


async def test_request_needs_owner(tmp_path):
    world, hub, _ = owned(tmp_path)
    await world.write(ADMIN, "/admin")
    ask = world.screen(OWNER)
    assert "@anya" in ask.text and not hub.access.packs(ADMIN.id)
    for user in (ADMIN, GUEST):  # подделанное нажатие прав не даёт
        await world.click(user, ask, f"a:yes:{user.id}:")
    assert not hub.access.packs(ADMIN.id) and not hub.access.packs(GUEST.id)
    count = len([1 for c, _ in world.log if c == OWNER.id])
    await world.write(ADMIN, "/admin")  # повторная заявка владельца не дёргает
    assert len([1 for c, _ in world.log if c == OWNER.id]) == count
    await world.press(OWNER, "Принять")
    assert hub.access.packs(ADMIN.id) and "принял" in heard(world, ADMIN)
    assert Access(tmp_path / "data", OWNER.id).packs(ADMIN.id)  # помнит после перезапуска
    await world.write(OWNER, "/admin")
    await world.press(OWNER, "❌ Аня")
    assert not hub.access.packs(ADMIN.id)
    await world.write(ADMIN, "/create")
    assert "только админам" in heard(world, ADMIN)


async def test_guest_cannot_reach_packs(tmp_path):
    world, hub, src = owned(tmp_path)
    stored = await hub.library.add(src)
    await world.write(GUEST, "/game", GROUP)
    game = hub.games[GROUP]
    view = world.messages[GROUP, game.lobby_message]
    await world.click(GUEST, view, find(view, "view")[0])
    await world.click(GUEST, view, f"c:{game.id}:pk:{stored.id}")
    await world.click(GUEST, view, f"c:{game.id}:in:0")
    assert game.view == "main" and game.pack is None and "только админам" in world.popups[-1][1]
    for command in ("/create", "/packs", "/start e"):
        await world.write(GUEST, command)
        assert "только админам" in heard(world, GUEST)
    await world._feed(message=world._message(GUEST.id, GUEST, document=dict(
        file_id="x", file_unique_id="x", file_name="a.siq")))
    assert "только админам" in heard(world, GUEST) and len(hub.library.list()) == 1
    await world.click(GUEST, view, "e:-:create:0,,mini")
    assert not hub.games[GROUP].pack
    await world.click(OWNER, view, f"c:{game.id}:pk:{stored.id}")
    assert game.pack is stored


async def test_admin_uses_but_never_deletes(tmp_path):
    world, hub, src = owned(tmp_path)
    await accept(world)
    await world.send(ADMIN, src)
    pack_id = hub.library.list()[0][0]
    await world.write(ADMIN, "/packs")
    await world.press(ADMIN, "Тест")
    screen = world.screen(ADMIN)
    assert not any("🗑" in b.text for b in buttons(screen))
    for data in (f"a:del:{pack_id}:", f"a:del!:{pack_id}:"):
        await world.click(ADMIN, screen, data)
    assert hub.library.list() and "только владелец" in world.popups[-1][1]
    await world.press(ADMIN, "Открыть в редакторе")
    draft = world.dispatcher["editor"].session(ADMIN).draft
    assert draft.pack.question_count == 1 and not any("Удалить пак" in b.text for b in buttons(world.screen(ADMIN)))
    await world.click(ADMIN, world.screen(ADMIN), f"e:{draft.id}:drop:{draft.rev},,")
    assert draft.id in world.dispatcher["editor"].drafts.all
    await world.press(ADMIN, "Для игры")
    assert pack_id in dict(hub.library.list())  # правка админа не трогает исходный пак


async def test_owner_deletes_unless_in_use(tmp_path):
    world, hub, src = owned(tmp_path)
    game = await lobby(world, hub, src, people(1))
    pack_id = game.pack.id
    assert await hub.is_boss(game, OWNER.id) and not game.is_host(OWNER.id)
    await world.write(OWNER, "/packs")
    await world.press(OWNER, "Тест")
    await world.press(OWNER, "Удалить из бота")
    assert "выбран в игре" in world.popups[-1][1]
    game.pack = None
    await world.press(OWNER, "Удалить из бота")
    assert hub.library.list()
    screen = world.screen(OWNER)
    await world.click(OWNER, screen, find(screen, pack_id)[0])
    assert not hub.library.list()


async def test_no_owner_keeps_everything_open(tmp_path):
    world, hub = setup(tmp_path)
    assert hub.access.packs(HOST.id) and hub.access.delete_drafts(HOST.id) and not hub.access.is_owner(0)
    await world.write(HOST, "/admin")
    assert "OWNER_ID" in heard(world, HOST)


async def test_permanent_menu(tmp_path):
    """Кнопки под полем ввода заменяют команды и меняются вместе с правами."""
    world, hub, _ = owned(tmp_path)
    for user in (OWNER, ADMIN, GUEST):
        await world.write(user, "/start")
    assert world.menus == {OWNER.id: [PLAY, EDITOR, PACKS, ADMIN_MENU, PANEL, RULES],
                           ADMIN.id: [PLAY, ASK, PANEL, RULES], GUEST.id: [PLAY, ASK, PANEL, RULES]}
    await world.write(ADMIN, ASK)
    await world.press(OWNER, "Принять")
    assert world.menus[ADMIN.id] == [PLAY, EDITOR, PACKS, UPDATE, PANEL, RULES]
    for name, piece in ((ADMIN_MENU, "Ты владелец"), (PACKS, "Паки в боте"), (PANEL, "Пульт доступен"), (RULES, "Как проходит")):
        await world.write(OWNER, name)
        assert piece in heard(world, OWNER)
    await world.write(GUEST, PLAY)
    assert buttons(world.screen(GUEST))[0].url.endswith("?startgroup=game")
    await world.write(GUEST, EDITOR)  # набрал название кнопки руками
    assert "только админам" in heard(world, GUEST)
    await world.write(OWNER, EDITOR)
    await world.press(OWNER, "Новый пак")
    await world.press(OWNER, "Мини")
    await world.write(OWNER, PACKS)  # редактор ждёт название, но кнопка меню — не название
    assert not world.dispatcher["editor"].drafts.of(OWNER.id)
    await world.write(OWNER, "/admin")
    await world.press(OWNER, "❌ Аня")
    assert world.menus[ADMIN.id] == [PLAY, PANEL, RULES]
    world.menus.clear()
    note = tmp_path / "restart.json"
    note.write_text(f'[{OWNER.id}, "✅ Обновился"]', "utf-8")
    await greet(hub, note)
    assert ADMIN_MENU in world.menus[OWNER.id] and not note.exists()
