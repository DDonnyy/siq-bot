"""Команды, файлы и кнопки Телеграма."""
from __future__ import annotations

import logging
import secrets
import time
from pathlib import Path

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import JOIN_TRANSITION, ChatMemberUpdatedFilter, Command, CommandObject, CommandStart
from aiogram.methods import AnswerWidgetQuery, SendMessage
from aiogram.types import BotCommand, CallbackQuery, ChatMemberUpdated, Message, WidgetQuery

from . import links, looks
from .access import ADMIN, ASK, DENIED, EDITOR, PACKS, PANEL, PLAY, RULES, UPDATE
from .download import Downloader
from .editor import Editor
from .game import NEW_GAME, Alert, Btn, cut, esc, keyboard
from .hub import Hub
from .pack import PackError
from .update import UpdateError

log = logging.getLogger(__name__)
router = Router()
GROUP = F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP})
PRIVATE = F.chat.type == ChatType.PRIVATE
SIQ = F.document.file_name.lower().endswith(".siq")

COMMANDS = [BotCommand(command=c, description=d) for c, d in (
    ("game", "Новая игра"), ("create", "Создать или изменить пак"),
    ("packs", "Все паки"), ("admin", "Админы бота"), ("update", "Проверить обновления"),
    ("join", "Войти в игру"), ("leave", "Выйти из игры"), ("score", "Счёт"),
    ("panel", "Пульт ведущего"), ("pause", "Пауза / продолжить"), ("skip", "Пропустить вопрос"),
    ("next", "Следующий раунд"), ("nohost", "Доиграть без ведущего"), ("stop", "Закончить игру"), ("help", "Как играть"))]

HELP = """🎲 <b>Своя игра в Телеграме</b>

1. Нажми здесь «🎲 Играть» и выбери группу. Если я уже в ней, можно написать там /game.
2. Пришли пак .siq: ответом на моё сообщение в группе или сюда, в личку. Большой пак — ссылкой на Яндекс Диск или Google Диск, тоже сюда.
3. Один жмёт «Стать ведущим», остальные — «Играю».
4. «Начать игру» — и дальше веду я.

<b>Как проходит вопрос</b>
Я присылаю текст, картинку, музыку или видео. Когда медиа доиграет, появится кнопка 🔴 <b>ОТВЕТИТЬ</b>. Кто нажал первым, тот и пишет ответ. Ведущий решает у себя в личке, верно или нет, а если нет — кнопка снова открыта для остальных.

<b>Вопросы «найди на картинке»</b>
Я пришлю картинку с сеткой, ответ — клетка: <code>Д7</code>.

<b>Устная игра</b>
Созвонитесь и включи её кнопкой в лобби: отвечаете вслух, ведущий жмёт «Верно» или «Неверно», в чат писать ничего не нужно.

<b>Финал и ставки</b>
Ставки и ответы пишутся мне в личку, поэтому заранее нажми здесь «Старт». В каждой теме финала можно поставить несгораемую сумму, даже если на счету ноль: ниже нуля финал не уводит.

«🎛 Пульт» — пауза, пропуск, счёт, раунд.

<b>Свой пак</b>
«🛠 Редактор» в личке: соберу .siq с нуля или открою готовый."""


def thread_of(message: Message) -> int | None:
    return message.message_thread_id if message.is_topic_message else None


# --- команды -----------------------------------------------------------------

@router.message(CommandStart(), PRIVATE)
async def start(message: Message, command: CommandObject, hub: Hub, editor: Editor) -> None:
    payload, menu = command.args or "", hub.access.menu(message.from_user.id)
    if payload.startswith("h_"):
        await hub.tg(message.answer(await hub.become_host(payload[2:], message.from_user), reply_markup=menu))
    elif payload == "e":
        await create(message, hub, editor)
    elif payload == "p":
        if not await hub.open_prompt(message.from_user.id):
            await hub.tg(message.answer("Готово! Когда понадобится ставка или секретный ответ, я напишу сюда.", reply_markup=menu))
    else:
        await hub.tg(message.answer(HELP, reply_markup=menu))


@router.message(Command("create", "edit"), PRIVATE)
@router.message(PRIVATE, F.text == EDITOR)
async def create(message: Message, hub: Hub, editor: Editor) -> None:
    if not hub.access.packs(message.from_user.id):
        await hub.tg(message.answer(DENIED))
        return
    await editor.open(message.from_user)


@router.message(Command("create", "edit"), GROUP)
async def create_in_group(message: Message, hub: Hub) -> None:
    await hub.reply(message.answer("🛠 Паки собираем в личке, чтобы никто не увидел ответы.", reply_markup=keyboard(
        [Btn(text="Открыть редактор", url=hub.link("e"))])))


@router.message(Command("packs"), PRIVATE)
@router.message(PRIVATE, F.text == PACKS)
async def packs(message: Message, hub: Hub) -> None:
    if not hub.access.packs(message.from_user.id):
        await hub.tg(message.answer(DENIED))
        return
    text, kb = hub.access.packs_view(hub.library)
    await hub.tg(message.answer(text, reply_markup=kb))


@router.message(Command("admin"), PRIVATE)
@router.message(PRIVATE, F.text.in_({ADMIN, ASK}))
async def admin(message: Message, hub: Hub) -> None:
    access, user = hub.access, message.from_user
    if not access.owner:
        await hub.tg(message.answer("У бота не указан владелец: впиши OWNER_ID в .env. Пока паки доступны всем."))
    elif access.is_owner(user.id):
        text, kb = access.admins_view()
        await hub.tg(message.answer(text, reply_markup=kb))
    elif access.request(user):
        text, kb = access.ask_view(user.id)
        await hub.tg.soft(SendMessage(chat_id=access.owner, text=text, reply_markup=kb))
        await hub.tg(message.answer("📨 Заявка отправлена владельцу. Напишу, когда он ответит."))
    else:
        await hub.tg(message.answer({
            "admin": "✅ Ты админ: паки — /packs, редактор — /create, обновить бота — /update.",
            "wait": "⏳ Заявка уже у владельца, жди ответа."}.get(access.state(user.id), "🚫 Владелец не дал доступ.")))


@router.message(Command("update"), PRIVATE)
@router.message(PRIVATE, F.text == UPDATE)
async def update(message: Message, hub: Hub) -> None:
    if not hub.access.staff(message.from_user.id):
        await hub.tg(message.answer("Обновлять бота могут только владелец и админы."))
        return
    note = await hub.tg(message.answer("🔄 Проверяю обновления…"))
    text, kb = await news_view(hub, message.from_user.id)
    await hub.tg.soft(note.edit_text(text, reply_markup=kb))


def to_admin(hub: Hub, user: int) -> list[Btn]:
    """Меню /admin есть только у владельца."""
    return [Btn(text="← Назад", callback_data="a:admin::")] if hub.access.is_owner(user) else []


async def news_view(hub: Hub, user: int):
    back = to_admin(hub, user)
    again = [Btn(text="🔄 Проверить ещё раз", callback_data="a:upd::")]
    try:
        news = await hub.updater.check()
    except UpdateError as e:
        return f"⚠️ Не получилось проверить: {esc(str(e))}", keyboard(again, back)
    if not news.log:
        return f"✅ Стоит последняя версия, <code>{news.current[:7]}</code>.", keyboard(again, back)
    changes = "\n".join(f"• {esc(cut(line, 150))}" for line in news.log)
    return f"🆕 <b>Есть обновление</b>\n\n{changes}\n\nБот перезапустится, это займёт до минуты.", keyboard(
        [Btn(text="⬇️ Обновить и перезапустить", callback_data=f"a:upd!:{news.target}:", style="success")], back)


async def staff_button(hub: Hub, message: Message, user: int, action: str, arg: str) -> str | None:
    """Обновление и перезапуск. Права уже проверены."""
    async def show(text: str, kb=None) -> None:
        await hub.tg.soft(message.edit_text(text, reply_markup=kb))
    if action == "upd":
        await show("🔄 Проверяю обновления…")
        await show(*await news_view(hub, user))
        return None
    if hub.updater.lock.locked():
        return "Уже обновляюсь"
    if any(g.status == "running" for g in hub.games.values()):
        return Alert("Сейчас идёт игра. Закончи её и попробуй снова.")
    if hub.restart is None:
        return Alert("Перезапустить себя не могу: бот запущен без сторожа.")
    async with hub.updater.lock:
        if action == "upd!":
            await show("⬇️ Обновляюсь…")
            try:
                await hub.updater.install(arg)
            except UpdateError as e:
                await show(f"⚠️ {esc(str(e))}", keyboard([Btn(text="🔄 Проверить ещё раз", callback_data="a:upd::")],
                                                         to_admin(hub, user)))
                return None
            if any(g.status == "running" for g in hub.games.values()):  # начали, пока качали
                await show("✅ Новая версия скачана. Включится после перезапуска: идёт игра.",
                           keyboard([Btn(text="♻️ Перезапустить", callback_data="a:restart::")], to_admin(hub, user)))
                return None
        await show("♻️ Перезапускаюсь…")
        hub.restart(message.chat.id, "✅ Обновился и снова работаю." if action == "upd!" else "✅ Перезапустился и снова работаю.")
    return None


async def access_button(query: CallbackQuery, hub: Hub, editor: Editor) -> str | None:
    """Кнопки «a:…»: заявки и список паков. Права проверяются при каждом нажатии."""
    _, action, arg, _ = query.data.split(":", 3)
    access, user, message = hub.access, query.from_user.id, query.message
    if not isinstance(message, Message):
        return None

    async def show(view) -> None:
        await hub.tg.soft(message.edit_text(view[0], reply_markup=view[1]))
    if action in ("upd", "upd!", "restart"):
        return await staff_button(hub, message, user, action, arg) if access.staff(user) else None
    if action == "admin":
        if access.is_owner(user):
            await show(access.admins_view())
        return None
    if action in ("yes", "no"):
        if not access.is_owner(user):
            return None
        before = access.state(int(arg))
        if not access.decide(int(arg), action == "yes"):
            return "Такой заявки нет"
        if access.state(int(arg)) != before:
            await hub.tg.soft(SendMessage(chat_id=int(arg), reply_markup=access.menu(int(arg)), text="✅ Владелец принял тебя в админы. Паки: /packs, редактор: /create, обновление бота: /update."
                                          if action == "yes" else "🚫 Доступа к пакам нет: так решил владелец."))
        await show(access.admins_view())
        return "Принят" if action == "yes" else "Доступа нет"
    if not access.packs(user):
        return Alert(DENIED)
    if action == "packs":
        await show(access.packs_view(hub.library, int(arg)))
        return None
    name = dict(hub.library.list()).get(arg)
    if name is None:
        await show(access.packs_view(hub.library))
        return "Этого пака уже нет"
    if action == "pack":
        await show(access.pack_view(user, arg, name, editor.offer(user, arg)))
    elif action in ("del", "del!"):
        if not access.is_owner(user):
            return Alert("Удалять паки может только владелец бота.")
        if any(g.pack and g.pack.id == arg for g in hub.games.values()):
            return Alert("Этот пак сейчас выбран в игре. Удали его, когда она закончится.")
        if action == "del":
            await show(access.delete_view(arg, name))
        else:
            hub.library.remove(arg)
            await show(access.packs_view(hub.library))
            return "Удалил"
    return None


@router.message(Command("help"))
@router.message(PRIVATE, F.text == RULES)
async def show_help(message: Message, hub: Hub) -> None:
    private = message.chat.type == ChatType.PRIVATE
    await hub.tg(message.answer(HELP, reply_markup=hub.access.menu(message.from_user.id) if private else None))


@router.message(Command("game", "start"), GROUP)
async def new_game(message: Message, hub: Hub) -> None:
    if error := await hub.open_lobby(message.chat.id, thread_of(message)):
        await hub.tg(message.answer(error))


@router.message(Command("game"), PRIVATE)
@router.message(PRIVATE, F.text == PLAY)
async def game_in_private(message: Message, hub: Hub) -> None:
    await hub.tg(message.answer("Играем в группе. Выбери её, и я сразу открою там новую игру.", reply_markup=keyboard(
        [Btn(text="👥 Выбрать группу", url=f"https://t.me/{hub.username}?startgroup=game")])))


@router.message(Command("score"), GROUP)
async def score(message: Message, hub: Hub) -> None:
    game = hub.games.get(message.chat.id)
    if game and game.players:
        await game.send(f"🏆 <b>Счёт</b>\n\n{game.scores()}", rich=looks.scores(game, "🏆 Счёт"),
                        screen=game.score_screen("🏆 Счёт"))
    else:
        await hub.tg(message.answer("Сейчас никто не играет."))


@router.message(Command("panel"))
@router.message(PRIVATE, F.text == PANEL)
async def panel(message: Message, hub: Hub) -> None:
    user = message.from_user.id
    game = next((g for g in hub.of_user(user) if g.status == "running"), None) \
        if message.chat.type == ChatType.PRIVATE else hub.games.get(message.chat.id)
    if not game or game.status != "running" or not await hub.is_boss(game, user):
        await hub.reply(message.answer("Пульт доступен ведущему или админу, когда игра идёт."))
        return
    text, kb = hub.panel(game)
    if not (await game.open_pult() if game.is_host(user) else await game.dm(user, text, kb)):
        await hub.reply(message.answer("Пульт приходит в личку: открой меня, нажми «Старт» и повтори /panel.",
                                       reply_markup=keyboard([Btn(text="Открыть личку", url=hub.link("p"))])))


@router.message(Command("join", "leave", "pause", "skip", "next", "stop", "nohost"), GROUP)
async def control(message: Message, command: CommandObject, hub: Hub) -> None:
    game = hub.games.get(message.chat.id)
    if game is None:
        await hub.tg(message.answer("Сейчас игры нет.", reply_markup=keyboard([NEW_GAME])))
        return
    action = command.command.lower()
    if game.status == "lobby" and action not in ("join", "leave"):
        await hub.reply(message.answer("Игра ещё не началась."))
        return
    if text := await hub.control(game, message.from_user, action, "", None):
        await hub.reply(message.answer(esc(text)))


# --- паки ----------------------------------------------------------------------

@router.message(SIQ)
async def receive_pack(message: Message, hub: Hub, downloader: Downloader, data: Path, editor: Editor) -> None:
    private = message.chat.type == ChatType.PRIVATE
    if not hub.access.packs(message.from_user.id):
        await hub.reply(message.answer(DENIED))
        return
    if private and editor.wants_siq(message.from_user.id):
        await editor.on_message(message)
        return
    if private:
        game = next((g for g in hub.of_user(message.from_user.id) if g.status == "lobby"), None)
    else:
        game = hub.games.get(message.chat.id)
        if game and game.status != "lobby":
            await hub.reply(message.answer("Игра уже идёт. Этот пак можно прислать мне в личку, он сохранится на потом."))
            return
        if game is None:
            await hub.open_lobby(message.chat.id, thread_of(message))
            game = hub.games[message.chat.id]
    if game and game.preparing:
        await hub.reply(message.answer("Подожди, я ещё готовлю предыдущий пак."))
        return
    await import_pack(message, hub, editor, data, game, lambda target, _: downloader.fetch(message, target))


@router.message(PRIVATE, F.text.func(links.parse))
async def receive_link(message: Message, hub: Hub, data: Path, editor: Editor) -> None:
    """Ссылка на Яндекс Диск или Google Диск: так пак может весить больше, чем отдаёт Телеграм."""
    user = message.from_user.id
    if not hub.access.packs(user):
        await hub.reply(message.answer(DENIED))
        return
    if editor.wants_text(user):  # редактор ждёт текст — это ему
        await editor.on_message(message)
        return
    game = next((g for g in hub.of_user(user) if g.status == "lobby"), None)
    if game and game.preparing:
        await hub.reply(message.answer("Подожди, я ещё готовлю предыдущий пак."))
        return
    link = links.parse(message.text)
    await import_pack(message, hub, editor, data, game, lambda target, progress: links.fetch(link, target, progress))


async def import_pack(message: Message, hub: Hub, editor: Editor, data: Path, game, fetch) -> None:
    """Скачивает пак через fetch(куда, ход загрузки), кладёт в библиотеку и, если есть лобби, в игру."""
    private = message.chat.type == ChatType.PRIVATE
    note = await hub.reply(message.answer("📥 Скачиваю пак…"))
    shown = time.monotonic()

    async def progress(done: int, size: int) -> None:
        nonlocal shown
        if time.monotonic() - shown > 4:
            shown = time.monotonic()
            total = f" из {size / links.MB:.0f}" if size else ""
            await hub.tg.soft(note.edit_text(f"📥 Скачиваю пак: {done / links.MB:.0f}{total} МБ"))
    target = data / "tmp" / f"{secrets.token_hex(8)}.siq"
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        await fetch(target, progress)
        if game and (game.status != "lobby" or game.preparing):  # пока качали, игру начали или ставят другой пак
            game = None
        await hub.tg(note.edit_text("🎞 Готовлю картинки, музыку и видео. Большой пак может занять пару минут…"))
        if game:
            error = await hub.use_pack(game, target)
            if error:
                raise PackError(error)
            pack = game.pack
        else:
            pack = await hub.library.add(target)
        bad = f"\n⚠️ Не прочиталось файлов: {len(pack.failed)}" if pack.failed else ""
        where = "" if game else "\nВ группе он появится по кнопке «📦 Пак»."
        await hub.tg(note.edit_text(f"✅ Пак «{esc(pack.pack.name)}» готов: вопросов {pack.pack.question_count}.{where}{bad}",
                                    reply_markup=keyboard([editor.offer(message.from_user.id, pack.id)]) if private else None))
    except PackError as e:
        await hub.tg(note.edit_text(f"⚠️ {esc(e)}"))
    except Exception:
        log.exception("пак %s", message.document.file_name if message.document else "по ссылке")
        await hub.tg(note.edit_text("⚠️ Не получилось загрузить пак. Попробуй ещё раз."))
    finally:
        target.unlink(missing_ok=True)


# --- игра ------------------------------------------------------------------------

@router.callback_query()
async def button(query: CallbackQuery, hub: Hub, editor: Editor) -> None:
    text = None
    try:
        data = query.data or ""
        if data.startswith("a:"):
            text = await access_button(query, hub, editor)
        elif data == NEW_GAME.callback_data:
            if isinstance(query.message, Message) and query.message.chat.type != ChatType.PRIVATE:
                text = await hub.open_lobby(query.message.chat.id, thread_of(query.message))
        elif data.startswith("e:"):
            text = await editor.on_callback(query) if hub.access.packs(query.from_user.id) else Alert(DENIED)
        else:
            text = await hub.on_callback(query)
    except (ValueError, IndexError):
        log.warning("странная кнопка %r", query.data)
    finally:
        try:
            await query.answer(text[:200] if text else None, show_alert=isinstance(text, Alert))
        except TelegramAPIError:
            pass  # нажатие устарело


@router.widget_query()
async def widget_button(query: WidgetQuery, hub: Hub) -> None:
    text = None
    try:
        text = await hub.on_stage(query.from_user.id, query.data)
    except (ValueError, IndexError):
        log.warning("странный запрос виджета %r", query.data)
    finally:  # без ответа виджет ждёт 15 секунд и показывает ошибку
        await hub.tg.soft(AnswerWidgetQuery(widget_query_id=query.id, data=text or None))


@router.message(F.text, ~F.text.startswith("/"))
async def text_message(message: Message, hub: Hub, editor: Editor) -> None:
    if message.from_user is None:
        return
    private = message.chat.type == ChatType.PRIVATE
    expected, reply = await hub.on_text(message.chat.id, message.from_user.id, message.text, private)
    if reply:
        await hub.reply(message.reply(esc(reply)))
    if private and not expected and hub.access.packs(message.from_user.id):  # сначала игра, потом редактор
        await editor.on_message(message)


@router.message(PRIVATE, F.photo | F.audio | F.voice | F.video | F.video_note | F.animation | F.sticker | F.document)
async def media_message(message: Message, hub: Hub, editor: Editor) -> None:
    if hub.access.packs(message.from_user.id):
        await editor.on_message(message)


@router.message(F.migrate_to_chat_id)
async def migrated(message: Message, hub: Hub) -> None:
    hub.migrate(message.chat.id, message.migrate_to_chat_id)


@router.my_chat_member(ChatMemberUpdatedFilter(JOIN_TRANSITION), GROUP)
async def added(event: ChatMemberUpdated) -> None:
    await event.answer("Привет! Я проведу «Свою игру» по любому паку .siq.", reply_markup=keyboard([NEW_GAME]))
