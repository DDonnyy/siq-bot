"""Все игры бота: лобби, кнопки управления, маршрутизация нажатий и сообщений."""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import re
import time
from pathlib import Path
from typing import Callable

from aiogram import Bot
from aiogram.methods import GetChatMember
from aiogram.types import CallbackQuery, InlineKeyboardButton as Btn, Message, User

from . import looks, rules
from .access import DENIED, Access
from .game import Alert, Game, NextRound, Player, SkipQuestion, Stage, StopGame, cut, esc, keyboard, num
from .library import Library
from .pack import PackError
from .tg import Tg
from .update import Updater

log = logging.getLogger(__name__)
PAGE = 8


class Hub:
    def __init__(self, bot: Bot, username: str, library: Library, data: Path, owner: int = 0):
        self.bot, self.username, self.library = bot, username, library
        self.tg = Tg(bot, self.migrate)
        self.access = Access(data, owner)
        self.updater = Updater(Path(__file__).resolve().parent.parent)
        self.restart: Callable[[int, str], None] | None = None  # ставит __main__: остановиться и запуститься снова
        self.saves = data / "games"
        self.saves.mkdir(parents=True, exist_ok=True)
        self.games: dict[int, Game] = {}  # по чату
        self.stages: dict[str, Stage] = {}
        self.no_widgets = False  # Телеграм не принял виджет — больше не пробуем

    def link(self, payload: str) -> str:
        return f"https://t.me/{self.username}?start={payload}"

    def chat_buttons(self, game: Game) -> list[list[Btn]]:
        """Кнопки группы на время игры: вместо /join, /score и /panel."""
        return [[self.ctl(game, "🙋 Войти", "join"), self.ctl(game, "🏆 Счёт", "points"), self.ctl(game, "🎛 Пульт", "panel")]]

    # --- хранение ----------------------------------------------------------------

    def save(self, game: Game) -> None:
        if game.status in ("running", "suspended"):
            path = self.saves / f"{game.id}.json"
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(game.dump(), ensure_ascii=False), "utf-8")
            tmp.replace(path)

    def forget(self, game: Game) -> None:
        (self.saves / f"{game.id}.json").unlink(missing_ok=True)
        if self.games.get(game.chat_id) is game:
            del self.games[game.chat_id]

    def load_saved(self) -> list[Game]:
        for path in self.saves.glob("*.json"):
            try:
                game = Game.restore(self, json.loads(path.read_text("utf-8")))
                self.games[game.chat_id] = game
            except Exception:
                log.exception("не восстановилась игра %s", path.name)
        return list(self.games.values())

    async def announce_restored(self) -> None:
        for game in self.load_saved():
            with contextlib.suppress(Exception):
                await game.send("♻️ Бот перезапустился, счёт на месте.", keyboard([self.ctl(game, "▶️ Продолжить игру", "go")]))

    async def shutdown(self) -> None:
        for game in list(self.games.values()):
            if game.task and not game.task.done():
                game.task.cancel()
                await asyncio.wait([game.task])

    def migrate(self, old: int, new: int) -> None:
        """Группа стала супергруппой — у неё сменился id."""
        if game := self.games.pop(old, None):
            game.chat_id = new
            self.games[new] = game
            self.save(game)

    # --- лобби -------------------------------------------------------------------

    @staticmethod
    def ctl(game: Game, text: str, action: str, arg: object = "", style: str | None = None) -> Btn:
        return Btn(text=text, callback_data=f"c:{game.id}:{action}:{arg}", style=style)

    def lobby_view(self, game: Game):
        b = lambda *a, **k: self.ctl(game, *a, **k)  # noqa: E731
        if game.view == "settings":
            rows = [[b(rules.label(game.settings, key), "set", key)] for key in rules.SETTINGS]
            return "⚙️ <b>Правила игры</b>\nНажми на строку, чтобы сменить значение.", \
                keyboard(*rows, [b("← Назад", "view", "main")])
        if game.view.startswith("packs"):
            page = int(game.view[5:] or 0)
            entries = [("in", p.name, f"📥 {p.stem}") for p in self.library.inbox_files()]
            entries += [("pk", pid, name) for pid, name in self.library.list()]
            keys = {"in": {p.name: i for i, p in enumerate(self.library.inbox_files())}}
            rows = [[b(cut(name, 60), kind, keys["in"][ref] if kind == "in" else ref)]
                    for kind, ref, name in entries[page * PAGE:(page + 1) * PAGE]]
            nav = [b("‹", "view", f"packs{page - 1}")] if page else []
            nav += [b("›", "view", f"packs{page + 1}")] if len(entries) > (page + 1) * PAGE else []
            text = "📦 <b>Выбери пак</b>" if entries else "📦 Библиотека пока пустая."
            return f"{text}\n\nНовый можно добавить файлом .siq: ответом на это сообщение или в личку боту.", \
                keyboard(*rows, nav, [b("← Назад", "view", "main")])
        if game.preparing:
            pack = f"⏳ {esc(game.preparing)}"
        elif game.pack:
            p = game.pack.pack
            pack = f"<b>{esc(p.name)}</b> · раундов: {len(p.rounds)}, вопросов: {p.question_count}"
            pack += f"\n<i>Авторы: {esc(cut(', '.join(p.authors), 200))}</i>" if p.authors else ""
            pack += f"\n⚠️ Не прочиталось файлов: {len(game.pack.failed)}" if game.pack.failed else ""
        else:
            pack = "не выбран. Его выбирает админ бота: «📦 Пак» или файл .siq ответом сюда" if self.access.owner else \
                "не выбран. Пришли файл .siq ответом на это сообщение или в личку боту"
        host = "🤖 без ведущего, проверяет бот" if game.auto else esc(game.host.name) if game.host else "нужен"
        names = ", ".join(esc(p.name) for p in game.players.values()) or "пока никого"
        text = (f"🎲 <b>Своя игра</b>\n\n📦 Пак: {pack}\n🎤 Ведущий: {host}\n"
                f"👥 Игроки ({len(game.players)}): {names}\n\n"
                f"<i>{esc(rules.label(game.settings, 'mode'))}</i>")
        if game.settings["oral"]:
            text += "\n<i>🗣 Без ведущего устная игра не работает: ответы пишутся в чат</i>" if game.auto else \
                "\n<i>🗣 Отвечаем вслух, в чат ничего писать не нужно. Созвонитесь!</i>"
        if game.settings["solo"]:
            text += "\n<i>🧪 Тест в одиночку: ведущий может нажать «Играю»</i>"
        host_row = [b("🎤 Освободить место ведущего", "unhost")] if game.host else \
            [Btn(text="🎤 Стать ведущим", url=self.link(f"h_{game.id}")),
             b("👤 С ведущим" if game.auto else "🤖 Без ведущего", "auto")]
        ready = game.pack and game.players and (game.host or game.auto) and not game.preparing
        return text, keyboard(
            [b("🙋 Играю", "join", style="primary"), b("🚪 Выйти", "leave")], host_row,
            [b(rules.label(game.settings, "oral"), "set", "oral")] if game.host else [],
            [b("📦 Пак", "view", "packs0")] + ([b("⚙️ Правила", "view", "settings")] if game.host else []),
            [b("▶️ Начать игру", "start", style="success")] if ready else [])

    async def refresh(self, game: Game) -> None:
        if game.status == "lobby" and game.lobby_message:
            text, kb = self.lobby_view(game)
            await game.edit(game.lobby_message, text, kb, rich=looks.card(text))

    async def open_lobby(self, chat: int, thread: int | None) -> str | None:
        game = self.games.get(chat)
        if game and game.status in ("running", "suspended"):
            if game.status == "suspended":
                await game.send("Есть незаконченная игра.", keyboard(
                    [self.ctl(game, "▶️ Продолжить", "go"), self.ctl(game, "🛑 Закончить", "stop")]))
                return None
            return "Игра уже идёт. Закончить её: /stop"
        if game and game.preparing:
            return "Подожди, я ещё готовлю пак."
        old, game = game, Game(self, chat, thread)
        if old:  # новое лобби на месте старого: люди и пак сохраняются
            game.pack, game.host, game.auto, game.players = old.pack, old.host, old.auto, old.players
            game.settings = old.settings
        self.games[chat] = game
        text, kb = self.lobby_view(game)
        game.lobby_message = (await game.send(text, kb, rich=looks.card(text))).message_id
        return None

    async def use_pack(self, game: Game, src: Path) -> str | None:
        """Импортирует файл и ставит пак в лобби. → текст ошибки."""
        last = 0.0

        async def progress(done: int, total: int) -> None:
            nonlocal last
            if time.monotonic() - last > 4:
                last = time.monotonic()
                game.preparing = f"готовлю медиа: {done}/{total}"
                await self.refresh(game)
        game.preparing, game.view = "читаю пак…", "main"
        await self.refresh(game)
        try:
            game.pack = await self.library.add(src, progress)
            return None
        except PackError as e:
            return str(e)
        except Exception:
            log.exception("импорт %s", src)
            return "Не получилось прочитать пак. Подробности в логе бота."
        finally:
            game.preparing = ""
            await self.refresh(game)

    def by_id(self, game_id: str) -> Game | None:
        return next((g for g in self.games.values() if g.id == game_id), None)

    def of_user(self, user: int) -> list[Game]:
        return [g for g in self.games.values() if user in g.players or g.is_host(user)]

    @staticmethod
    def player(user: User) -> Player:
        return Player(user.id, cut(user.full_name.strip() or user.username or str(user.id), 32))

    async def become_host(self, game_id: str, user: User) -> str:
        game = self.by_id(game_id)
        if not game or game.status == "over":
            return "Эта игра уже закончилась."
        if game.is_host(user.id):
            return "Ты уже ведущий этой игры."
        if game.host:
            return f"Ведущий уже есть: {esc(game.host.name)}."
        if game.status != "lobby":
            return "Игра уже идёт без ведущего."
        if not game.settings["solo"]:
            game.players.pop(user.id, None)
        game.host, game.auto = self.player(user), False
        self.save(game)
        await self.refresh(game)
        return ("🎤 Ты ведущий! Сюда будут приходить правильные ответы и кнопки «верно/неверно».\n"
                "Возвращайся в группу и жми «Начать игру».")

    # --- пульт ведущего ----------------------------------------------------------

    def panel(self, game: Game):
        b = lambda *a, **k: self.ctl(game, *a, **k)  # noqa: E731
        pause = b("▶️ Продолжить", "pause") if game.paused else b("⏸ Пауза", "pause")
        return "🎛 <b>Пульт ведущего</b>", keyboard(
            [pause, b("⏭ Пропустить вопрос", "skip")], [b("✏️ Счёт", "score"), b("👉 Ход", "turn")],
            [b("👢 Удалить игрока", "kick"), b("⏩ След. раунд", "next")], [b("🛑 Закончить игру", "stop")],
            [b("🔁 Простой пульт", "plain")] if game.settings["pult"] == "widget" and not self.no_widgets else [])

    async def is_boss(self, game: Game, user: int) -> bool:
        """Ведущий, владелец бота, админ чата, а в игре без ведущего — любой игрок."""
        if game.is_host(user) or self.access.is_owner(user) or (game.auto and user in game.players):
            return True
        member = await self.tg.soft(GetChatMember(chat_id=game.chat_id, user_id=user))
        return member is not None and member.status in ("creator", "administrator")

    async def control(self, game: Game, user: User, action: str, arg: str, message: Message | None = None) -> str | None:
        """Кнопки «c:…» и одноимённые команды. → текст всплывашки."""
        uid = user.id
        if action == "join":
            if game.is_host(uid) and not game.settings["solo"]:
                return Alert("Ты ведущий. Чтобы играть, освободи место ведущего. "
                             "Проверить игру одному: «⚙️ Правила» → «🧪 Тест в одиночку».")
            if uid in game.players:
                return None if message else "Ты уже в игре"
            game.players[uid] = game.gone.pop(uid, None) or self.player(user)
            self.save(game)
            await self.refresh(game)
            if game.status == "running":
                await game.send(f"🙋 {esc(game.players[uid].name)} теперь в игре!")
            return "Ты в игре!"
        if action == "leave":
            if uid not in game.players:
                return None if message else "Ты и так не в игре"
            gone = game.remove_player(uid)
            self.save(game)
            await self.refresh(game)
            if game.status == "running":
                await game.send(f"🚪 {esc(gone.name)} выходит со счётом {num(gone.score)}.")
                if not game.players:
                    game.stop_with(StopGame())
            return "Ты вышел из игры"
        if action == "points":
            return Alert(cut("\n".join(f"{p.name}: {num(p.score)}" for p in game.ranking()) or "Никто не играет.", 190))
        if game.status == "lobby":
            return await self.lobby_control(game, uid, action, arg)
        if not await self.is_boss(game, uid):
            return None if message else "Это может только ведущий или админ"
        return await self.host_control(game, uid, action, arg, message)

    async def lobby_control(self, game: Game, uid: int, action: str, arg: str) -> str | None:
        if (action in ("pk", "in") or action == "view" and arg.startswith("packs")) and not self.access.packs(uid):
            return Alert(DENIED)
        # Правила меняет только ведущий, даже не админ группы; без ведущего они стандартные.
        if (action == "set" or action == "view" and arg == "settings") and not game.is_host(uid):
            return Alert("Правила меняет только ведущий." if game.host else
                         "Без ведущего правила стандартные. Чтобы их менять, стань ведущим.")
        # Есть ведущий — лобби управляет он. Вернуться из списка паков может и тот, кто выбирает пак.
        if game.host and (action in ("auto", "start", "unhost") or action == "view" and not self.access.packs(uid)) \
                and not await self.is_boss(game, uid):
            return Alert("Это может только ведущий.")
        if game.status != "lobby":  # игру начали, пока проверяли права
            return None
        if action == "unhost":
            game.host, game.view = None, "main"
            game.settings = rules.defaults()
        elif action == "auto":
            if game.host:  # кнопка осталась со старого экрана
                return None
            game.auto = not game.auto
        elif action == "view":
            game.view = arg
        elif action == "set" and arg in rules.SETTINGS:
            rules.cycle(game.settings, arg)
            if game.host and not game.settings["solo"]:  # тест выключили — ведущий снова только ведёт
                game.players.pop(game.host.id, None)
        elif action == "pk":
            try:
                game.pack, game.view = await asyncio.to_thread(self.library.load, arg), "main"
            except Exception:
                log.exception("пак %s", arg)
                return "Этот пак больше не открывается"
        elif action == "in":
            files = self.library.inbox_files()
            if int(arg) >= len(files) or game.preparing:
                return None
            game.spawn(self.import_inbox(game, files[int(arg)]))
            return "Готовлю пак…"
        elif action == "start":
            if not game.pack or game.preparing:
                return Alert("Сначала выбери пак: пришли .siq или нажми «📦 Пак».")
            if not game.host and not game.auto:
                return Alert("Нужен ведущий. Или включи режим «Без ведущего».")
            if not game.players:
                return Alert("Нужен хотя бы один игрок.")
            if not (game.is_host(uid) or uid in game.players or await self.is_boss(game, uid)):
                return None
            if game.status != "lobby":  # второе нажатие, пока проверяли права
                return None
            text, _ = self.lobby_view(game)
            game.start()
            self.save(game)
            await game.edit(game.lobby_message, text, keyboard(
                *self.chat_buttons(game), [self.ctl(game, "🚪 Выйти из игры", "leave")]), rich=looks.card(text))
            if game.host:
                await game.open_pult()
            return "Поехали!"
        await self.refresh(game)
        return None

    async def import_inbox(self, game: Game, path: Path) -> None:
        if error := await self.use_pack(game, path):
            await game.send(f"⚠️ {esc(error)}")

    async def host_control(self, game: Game, uid: int, action: str, arg: str, message: Message | None) -> str | None:
        b = lambda *a, **k: self.ctl(game, *a, **k)  # noqa: E731
        target = game.players.get(int(arg)) if arg.lstrip("-").isdigit() else None
        if action == "go":
            if game.status == "suspended":
                game.start()
                self.save(game)
                if game.host:
                    await game.open_pult()
            return "Продолжаем"
        if action == "stop":
            text, kb = "Точно закончить игру?", keyboard(
                [b("🛑 Да, закончить", "stop!", style="danger"), b("Играем дальше", "nostop")],
                [b("🤖 Доиграть без ведущего", "nohost")] if game.host and game.status == "running" else [])
            if await game.dm(uid, text, kb):
                return None if message and message.chat.id == uid else "Подтверди в личке со мной"
            await game.send(text, kb)
            return None
        if action in ("nostop", "noscore"):
            if action == "noscore" and game.editing == (uid, int(arg)):
                game.editing = None
            await game.delete(message)
            return None
        if action == "stop!":
            await game.delete(message)
            if game.status == "suspended":
                await game.finish()
            else:
                game.stop_with(StopGame())
            return "Заканчиваем"
        if game.status != "running":
            return "Игра сейчас не идёт"
        if action == "panel":
            text, kb = self.panel(game)
            return "Пульт в личке со мной" if await (game.open_pult() if game.is_host(uid) else game.dm(uid, text, kb)) else \
                Alert("Пульт приходит в личку: открой меня, нажми «Старт» и попробуй снова.")
        if action == "pause":
            game.set_pause(not game.paused)
            game.spawn(game.send("⏸ Пауза" if game.paused else "▶️ Продолжаем!"))
            if message and game.is_host(message.chat.id):
                panel, kb = self.panel(game)
                if message.message_id == game.pult:
                    await game.set_kb(message, kb)
                else:
                    await game.edit(message, panel, kb, chat=message.chat.id)
            return None
        if action == "plain":
            if game.host and game.pult:
                await game.plain_pult()
            return None
        if action == "skip":
            if not game.in_question:
                return "Сейчас нет вопроса"
            game.stop_with(SkipQuestion())
            return "Пропускаем"
        if action == "next":
            game.stop_with(NextRound())
            return "Следующий раунд"
        if action == "nohost":
            await game.delete(message)
            if game.host:
                await game.close_pult()
                game.host, game.auto, game.editing = None, True, None
                self.save(game)
                await game.send("🤖 Ведущего больше нет, ответы теперь проверяет бот.")
                if game.in_question:  # возможно, ждали решения ведущего
                    game.stop_with(SkipQuestion())
            return None
        if action in ("score", "turn", "kick"):
            title = {"score": "✏️ Чей счёт поправить?", "turn": "👉 Кому отдать ход?", "kick": "👢 Кого удалить?"}[action]
            rows = [[b(f"{p.name}: {num(p.score)}", f"{action}!", p.id)] for p in game.ranking()] + [[b("← Назад", "nostop")]]
            if not await game.dm(uid, title, keyboard(*rows)):
                await game.send(title, keyboard(*rows))
            return None
        if target is None:
            return "Этого игрока уже нет"
        if action == "score!":
            game.editing = (uid, target.id)
            text = f"Счёт {esc(target.name)}: {num(target.score)}.\nНапиши <code>+300</code>, <code>-300</code> или новое число."
            if not await game.dm(uid, text, keyboard([b("← Назад", "noscore", target.id)])):
                return Alert("Открой личку с ботом и нажми «Старт» — число пишется там.")
        elif action == "turn!":
            game.chooser = target.id
            await game.send(f"👉 Ход переходит к {target.link}" + (". Сработает со следующего вопроса." if game.in_question else ", выбирай вопрос!"))
        elif action == "kick!":
            game.remove_player(target.id)
            await game.send(f"👢 {esc(target.name)} больше не играет.")
            if not game.players:
                game.stop_with(StopGame())
        self.save(game)
        return None

    async def edit_score(self, user: int, text: str) -> bool:
        m = re.fullmatch(r"\s*([+\-−]?)\s*(\d{1,9})\s*", text)
        game = next((g for g in self.games.values() if g.editing and g.editing[0] == user), None)
        if not m or not game:
            return False
        player, game.editing = game.players.get(game.editing[1]), None
        if player:
            value = int(m[2])
            player.score = value if not m[1] else player.score + (value if m[1] == "+" else -value)
            self.save(game)
            await game.send(f"✏️ Ведущий поправил счёт: {esc(player.name)} — <b>{num(player.score)}</b>")
            await game.dm(user, "Готово.")
        return True

    # --- входящие ----------------------------------------------------------------

    async def reply(self, method) -> Message:
        """Ответ на команду или сообщение. В группе уберётся вместе с прошлым вопросом."""
        sent = await self.tg(method)
        game = self.games.get(sent.chat.id)
        if game and game.settings["clean"]:
            game.trash.append(sent.message_id)
        return sent

    async def on_stage(self, user: int, data: str) -> str | None:
        """Кнопка «s:…» — из сообщения или с виджета."""
        kind, ident, action, arg = data.split(":", 3)
        stage = self.stages.get(ident)
        if kind != "s" or stage is None or stage.future.done():
            return None
        if stage.game.paused and not stage.game.is_host(user):
            return "⏸ Сейчас пауза"
        handler = stage.actions.get(action)
        result = handler(user, arg) if handler else None
        return await result if inspect.isawaitable(result) else result

    async def on_callback(self, query: CallbackQuery) -> str | None:
        kind, ident, action, arg = (query.data or "").split(":", 3)
        if kind == "s":
            return await self.on_stage(query.from_user.id, query.data)
        game = self.by_id(ident)
        if game is None:
            return "Эта игра уже закончилась"
        message = query.message if isinstance(query.message, Message) else None
        return await self.control(game, query.from_user, action, arg, message)

    async def on_text(self, chat: int, user: int, text: str, private: bool) -> tuple[bool, str | None]:
        """Текст, который не команда. → (ждала ли его игра, ответ пользователю)."""
        if private and await self.edit_score(user, text):
            return True, None
        games = self.of_user(user) if private else [g for g in [self.games.get(chat)] if g]
        for game in games:
            stage = game.stage
            if stage and stage.on_text and not stage.future.done() and not game.paused:
                result = stage.on_text(user, text, private)
                if result is not None:
                    return True, result if isinstance(result, str) else None
        return False, None

    async def open_prompt(self, user: int) -> bool:
        """Человек пришёл в личку по кнопке из группы — покажем, что от него ждут."""
        for game in self.of_user(user):
            if game.stage and game.stage.dm and await game.stage.dm(user):
                return True
        return False
