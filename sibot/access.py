"""Кто что может: владелец (OWNER_ID), админы с его разрешения, остальные только играют.

Без OWNER_ID ограничений нет: паки доступны всем, а удалить готовый пак из бота нельзя.
"""
from __future__ import annotations

import json
from pathlib import Path

from aiogram.types import InlineKeyboardButton as Btn, KeyboardButton, ReplyKeyboardMarkup, User

from .game import cut, esc, keyboard

DENIED = "🔒 Паки доступны только админам бота. Подать заявку: /admin мне в личку."
PAGE = 8
PLAY, EDITOR, PACKS, ADMIN, UPDATE, ASK, PANEL, RULES = (
    "🎲 Играть", "🛠 Редактор", "📦 Паки", "👑 Админка", "🔄 Обновления", "🙋 Стать админом", "🎛 Пульт ведущего", "❓ Как играть")


class Access:
    def __init__(self, data: Path, owner: int = 0):
        self.owner, self.path = owner, data / "admins.json"
        self.people: dict[int, dict] = {}  # id → {name, state: wait | admin | no}
        if self.path.exists():  # битый файл пусть остановит запуск, а не раздаст права заново
            self.people = {int(k): v for k, v in json.loads(self.path.read_text("utf-8")).items()}

    def _set(self, user: int, name: str, state: str) -> None:
        self.people[user] = {"name": name, "state": state}
        self._save()

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.people, ensure_ascii=False), "utf-8")
        tmp.replace(self.path)

    def state(self, user: int) -> str:
        return self.people.get(user, {}).get("state", "")

    def is_owner(self, user: int) -> bool:
        return bool(self.owner) and user == self.owner

    def packs(self, user: int) -> bool:
        """Выбирать, загружать и редактировать паки."""
        return not self.owner or self.is_owner(user) or self.state(user) == "admin"

    def staff(self, user: int) -> bool:
        """Обновлять и перезапускать бота. Без владельца — никто."""
        return bool(self.owner) and self.packs(user)

    def delete_drafts(self, user: int) -> bool:
        return not self.owner or self.is_owner(user)

    def request(self, user: User) -> bool:
        """Новая заявка. → False, если она уже есть или по ней решили."""
        if self.state(user.id):
            return False
        login = f" @{user.username}" if user.username else ""
        self._set(user.id, cut(user.full_name.strip() or "Без имени", 40) + login, "wait")
        return True

    def decide(self, user: int, yes: bool) -> bool:
        if user not in self.people:
            return False
        self._set(user, self.people[user]["name"], "admin" if yes else "no")
        return True

    # --- экраны -----------------------------------------------------------------

    def menu(self, user: int) -> ReplyKeyboardMarkup:
        """Постоянные кнопки под полем ввода в личке: у каждого по его правам."""
        rows = [[PLAY]] + ([[EDITOR, PACKS]] if self.packs(user) else [])
        if self.is_owner(user):
            rows.append([ADMIN])
        elif self.staff(user):
            rows.append([UPDATE])
        elif self.owner and self.state(user) != "no":
            rows.append([ASK])
        return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=t) for t in row] for row in (*rows, [PANEL, RULES])],
                                   resize_keyboard=True, is_persistent=True)

    def ask_view(self, user: int):
        return (f"🙋 <b>{esc(self.people[user]['name'])}</b> (id <code>{user}</code>) просится в админы.\n\n"
                "Админ выбирает, загружает и редактирует паки, обновляет бота. Удалять паки он не может."), keyboard(
            [Btn(text="✅ Принять", callback_data=f"a:yes:{user}:", style="success"),
             Btn(text="❌ Отказать", callback_data=f"a:no:{user}:", style="danger")])

    def admins_view(self):
        rows, text = [], ["👑 <b>Ты владелец бота</b>"]
        for state, title in (("wait", "Ждут решения"), ("admin", "Админы"), ("no", "Без доступа")):
            group = [(i, p["name"]) for i, p in self.people.items() if p["state"] == state]
            if group:
                text.append(f"<b>{title}</b>\n" + "\n".join(f"• {esc(n)}" for _, n in group[:30]))
            for i, name in group[:30]:
                row = [Btn(text=f"✅ {name}", callback_data=f"a:yes:{i}:")] if state != "admin" else []
                rows.append(row + ([Btn(text=f"❌ {name}", callback_data=f"a:no:{i}:")] if state != "no" else []))
        if len(text) == 1:
            text.append("Админов пока нет. Пусть человек напишет мне в личку /admin, а я спрошу тебя.")
        return "\n\n".join(text), keyboard(*rows, [Btn(text="🔄 Проверить обновления", callback_data="a:upd::")],
                                              [Btn(text="♻️ Перезапустить бота", callback_data="a:restart::")])

    def packs_view(self, library, page: int = 0):
        packs = library.list()
        page = max(0, min(page, (len(packs) - 1) // PAGE))
        rows = [[Btn(text=cut(name, 60), callback_data=f"a:pack:{i}:")] for i, name in packs[page * PAGE:(page + 1) * PAGE]]
        nav = [Btn(text="‹", callback_data=f"a:packs:{page - 1}:")] if page else []
        nav += [Btn(text="›", callback_data=f"a:packs:{page + 1}:")] if len(packs) > (page + 1) * PAGE else []
        return f"📦 <b>Паки в боте: {len(packs)}</b>\n\nДобавить: пришли сюда .siq или ссылку на Яндекс Диск или Google Диск, либо собери свой, /create", keyboard(*rows, nav) if rows else None

    def pack_view(self, user: int, pack_id: str, name: str, offer: Btn):
        return f"📦 <b>{esc(cut(name, 200))}</b>", keyboard(
            [offer], [Btn(text="🗑 Удалить из бота", callback_data=f"a:del:{pack_id}:")] if self.is_owner(user) else [],
            [Btn(text="← Все паки", callback_data="a:packs:0:")])

    def delete_view(self, pack_id: str, name: str):
        return f"Удалить пак «{esc(cut(name, 200))}» из бота? Вернуть его можно будет, только прислав файл заново.", keyboard(
            [Btn(text="🗑 Да, удалить", callback_data=f"a:del!:{pack_id}:", style="danger"),
             Btn(text="Оставить", callback_data=f"a:pack:{pack_id}:")])
