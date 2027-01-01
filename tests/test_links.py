"""Паки по ссылке: разбор ссылок, скачивание с подставного сервера и права."""
import shutil
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from sibot import links
from sibot.pack import PackError

from . import packs
from .crowd import HOST, lobby, people, setup
from .packs import question, text
from .test_access import ADMIN, GUEST, heard, owned
from .world import GROUP

LINK = "https://disk.yandex.ru/d/AbCdEf123"


@pytest.mark.parametrize("url, want", [
    (LINK, ("yandex", {"public_key": LINK})),
    (f"  {LINK}?w=1\n", ("yandex", {"public_key": LINK})),
    (f"{LINK}/Мои%20паки/a.siq", ("yandex", {"public_key": LINK, "path": "/Мои паки/a.siq"})),
    ("https://yadi.sk/i/AbCdEf123", ("yandex", {"public_key": "https://yadi.sk/i/AbCdEf123"})),
    ("https://drive.google.com/file/d/1A-b_C2345678/view?usp=sharing", ("google", "1A-b_C2345678")),
    ("https://drive.google.com/open?id=1A-b_C2345678", ("google", "1A-b_C2345678")),
    ("https://drive.google.com/drive/folders/1A-b_C2345678", None),
    ("https://disk.yandex.ru.evil.com/d/AbCdEf123", None),
    ("https://evil.com/?https://disk.yandex.ru/d/AbCdEf123", None),
    ("http://192.168.2.1/d/AbCdEf123", None),
    ("https://[битая", None),
    (f"смотри {LINK}", None),
    ("300", None), (None, None)])
def test_parse(url, want):
    got = links.parse(url)
    assert (got and (got[0], got[1]["id"] if got[0] == "google" else got[1])) == want


@pytest.mark.parametrize("url, want", [
    ("https://downloader.disk.yandex.ru/x", True), ("https://s1.storage.yandex.net/x", True),
    ("https://doc-0.googleusercontent.com/x", True), (links.GOOGLE, True),
    ("http://downloader.disk.yandex.ru/x", False), ("https://192.168.2.1/", False), ("https://127.0.0.1/", False),
    ("https://evilyandex.ru/", False), ("https://accounts.google.com/x", False),
    ("https://s1.yandex.net:8443/x", False), ("https://s1.yandex.net@evil.com/", False)])
def test_allowed(url, want):
    assert links.allowed(url) is want


@pytest.fixture
async def disk(monkeypatch):
    """Подставной диск: info — что отвечает Яндекс, body — содержимое файла."""
    state = SimpleNamespace(info={"type": "file"}, status=200, body=b"", type="application/zip", evil=False)

    async def info(_):
        return web.json_response(state.info | ({"file": str(server.make_url("/hop"))} if state.info.get("type") == "file" else {}),
                                 status=state.status)

    async def hop(_):
        raise web.HTTPFound("https://192.168.2.1/admin" if state.evil else "/file")

    async def file(_):
        return web.Response(body=state.body, content_type=state.type)
    app = web.Application()
    app.add_routes([web.get("/info", info), web.get("/hop", hop), web.get("/file", file)])
    server = TestServer(app)
    await server.start_server()
    real, home = links.allowed, str(server.make_url("/"))
    monkeypatch.setattr(links, "YANDEX_API", str(server.make_url("/info")))
    monkeypatch.setattr(links, "GOOGLE", str(server.make_url("/file")))
    monkeypatch.setattr(links, "allowed", lambda url: url.startswith(home) or real(url))
    yield state
    await server.close()


async def test_fetch(tmp_path, disk, monkeypatch):
    disk.body, seen, target = b"z" * 3_000_000, [], tmp_path / "x"

    async def progress(done, size):
        seen.append((done, size))
    await links.fetch(links.parse(LINK), target, progress)
    assert target.read_bytes() == disk.body and seen[-1] == (3_000_000, 3_000_000)

    async def fails(piece, link=LINK):
        with pytest.raises(PackError, match=piece):
            await links.fetch(links.parse(link), target)
    with monkeypatch.context() as m:
        m.setattr(links, "LIMIT", 2_000_000)
        await fails("слишком")
    with monkeypatch.context() as m:
        m.setattr(shutil, "disk_usage", lambda _: SimpleNamespace(free=links.RESERVE))
        await fails("не хватает места")
    disk.evil = True
    await fails("закрыт")
    disk.type = "text/html"  # Google вместо закрытого файла присылает страницу
    await fails("доступ открыт", "https://drive.google.com/open?id=1A-b_C2345678")
    disk.info = {"type": "dir"}
    await fails("папку")
    disk.status = 404
    await fails("не нашёл")


async def test_link_goes_to_lobby_and_library(tmp_path, disk):
    world, hub = setup(tmp_path)
    game = await lobby(world, hub, packs.pack(tmp_path / "a.siq", [question(100, text("В"), "О")]), people(1))
    old = game.pack.id
    disk.body = packs.pack(tmp_path / "b.siq", [question(100, text("Новый"), "О")]).read_bytes()
    await world.write(HOST, LINK, GROUP)
    assert game.pack.id == old  # в группе ссылки не трогаем
    await world.write(HOST, LINK)
    assert game.pack.id != old and len(hub.library.list()) == 2
    assert not list((tmp_path / "tmp").iterdir())
    disk.body = b"not a zip"
    await world.write(HOST, LINK)
    assert any("не открывается" in t for _, t in world.log) and len(hub.library.list()) == 2


async def test_only_admins_send_links(tmp_path, disk):
    world, hub, _ = owned(tmp_path)
    before = len(hub.library.list())
    disk.body = packs.pack(tmp_path / "b.siq", [question(100, text("Новый"), "О")]).read_bytes()
    await world.write(GUEST, LINK)
    assert len(hub.library.list()) == before and "📥" not in heard(world, GUEST)
    hub.access._set(ADMIN.id, "Админ", "admin")
    await world.write(ADMIN, LINK)
    assert len(hub.library.list()) == before + 1


async def test_editor_question_comes_first(tmp_path, disk, monkeypatch):
    """Редактор ждёт текст — ссылка достаётся ему; ждёт пак или ничего — скачивается."""
    world, hub = setup(tmp_path)
    editor, got = world.dispatcher["editor"], []

    async def on_message(message):
        got.append(message.text)
    monkeypatch.setattr(editor, "on_message", on_message)
    disk.body = packs.pack(tmp_path / "b.siq", [question(100, text("Новый"), "О")]).read_bytes()
    session = editor.session(HOST)
    session.ask = SimpleNamespace(kind="title")
    await world.write(HOST, LINK)
    assert got == [LINK] and not hub.library.list()
    session.ask = SimpleNamespace(kind="siq")
    await world.write(HOST, LINK)
    assert got == [LINK] and len(hub.library.list()) == 1
