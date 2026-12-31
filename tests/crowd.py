"""Боты-люди: ведущий и игроки, которые жмут кнопки и пишут ответы."""
from __future__ import annotations

import asyncio
import random

from aiogram import Dispatcher
from aiogram.types import User

from sibot import handlers
from sibot.drafts import Drafts
from sibot.editor import Editor
from sibot.game import Game
from sibot.hub import Hub

from .world import GROUP, FakeDownloader, World, find, widget

HOST = User(id=100, is_bot=False, first_name="Ведущий <b>")


def people(n: int) -> list[User]:
    return [User(id=200 + i, is_bot=False, first_name=f"Игрок&{i}") for i in range(n)]


class Crowd:
    def __init__(self, world: World, hub: Hub, players: list[User], answer=None):
        self.world, self.hub, self.players = world, hub, {p.id: p for p in players}
        self.answer = answer or (lambda uid: random.choice(["да", "Д7", "12", "не знаю", "б 3"]))
        self.skill = 0.5
        self.lazy = 0.1  # шанс промолчать

    async def drive(self, game: Game, timeout: float = 50) -> None:
        async with asyncio.timeout(timeout):
            while game.status == "running":
                try:
                    event = await asyncio.wait_for(self.world.events.get(), 0.2)
                except TimeoutError:
                    continue
                asyncio.create_task(self.react(*event))

    async def react(self, message, mentioned, forced) -> None:
        w, chat = self.world, message.chat.id
        text = message.text or message.caption or ""
        someone = self.players.get(mentioned)
        if chat == HOST.id:
            return await self.host(message)
        if chat > 0 and chat not in self.players:  # посторонние
            return
        if chat > 0:  # личка игрока
            me = self.players[chat]
            if random.random() < self.lazy:
                return
            if options := find(message, "v"):
                await w.click(me, message, random.choice(options))
            elif "Вопрос — в общем чате" in text:
                await w.write(me, self.answer(me.id))
            return
        if forced and someone:
            if random.random() > self.lazy:
                await w.write(someone, self.answer(someone.id), GROUP)
            return
        for action in ("q", "p", "b", "x", "o", "t"):
            options = find(message, action)
            if not options:
                continue
            if action == "p" and any(b.endswith(":a:") for b in find(message, "a")):
                break
            if someone:
                await w.click(someone, message, random.choice(options))
            return
        if press := find(message, "a"):
            if "ОТВЕТИТЬ" in message.reply_markup.inline_keyboard[-1][0].text:
                for p in random.sample(list(self.players.values()), len(self.players)):
                    if random.random() > self.lazy:
                        await w.click(p, message, press[0])


    async def host(self, message) -> None:
        """Ведущий судит только у себя в личке: на виджете или на карточке."""
        right = random.random() < self.skill
        if message.widget:
            state = widget(message)
            if state.get("k") == "j" and ready(state["st"]):
                await self.world.tap(HOST, message, "j:1" if right else "j:-1")
        elif (judge := find(message, "j")) and ready(message.text.splitlines()[-1]):
            await self.world.click(HOST, message, judge[0] if right else judge[1])


def ready(status: str) -> bool:
    """Игрок уже ответил (письменно или вслух), можно судить."""
    return status.startswith("💬") or "вслух" in status


def setup(tmp_path, flaky=0.0) -> tuple[World, Hub]:
    from sibot.library import Library
    world = World(flaky)
    hub = Hub(world.bot, "test_bot", Library(tmp_path / "data", tmp_path / "packs"), tmp_path / "data")
    handlers.router._parent_router = None  # один роутер на много тестов
    downloader = FakeDownloader(world)
    world.dispatcher = Dispatcher(
        hub=hub, downloader=downloader, data=tmp_path,
        editor=Editor(hub, Drafts(tmp_path / "data"), downloader, tmp_path / "data"))
    world.dispatcher.include_router(handlers.router)
    return world, hub


async def lobby(world: World, hub: Hub, src, players: list[User], host: bool = True, **settings) -> Game:
    """Проходит лобби честно, через команды и кнопки."""
    await world.write(HOST, "/game", GROUP)
    game = hub.games[GROUP]
    if host:
        await world.write(HOST, f"/start h_{game.id}")
        assert game.is_host(HOST.id)
    else:
        game.auto = True
    for p in players:
        world.opened.add(p.id)
        await world.write(p, "/join", GROUP)
    assert await hub.use_pack(game, src) is None
    game.settings.update(settings)
    return game


async def begin(world: World, game: Game, user: User) -> None:
    message = world.messages[GROUP, game.lobby_message]
    await world.click(user, message, find(message, "start")[0])
    assert game.status == "running"
