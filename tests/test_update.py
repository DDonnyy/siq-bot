"""Обновление с git: на настоящих временных репозиториях."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from sibot import update
from sibot.update import UpdateError, Updater

from .crowd import HOST, begin, lobby, people
from .test_access import ADMIN, GUEST, OWNER, accept, heard, owned
from .world import buttons


def git(where: Path, *args: str) -> str:
    who = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false"]
    return subprocess.run(["git", *who, *args], cwd=where, check=True, capture_output=True, text=True).stdout.strip()


def push(author: Path, code: str, message: str) -> str:
    (author / "sibot" / "__main__.py").write_text(code, "utf-8")
    git(author, "add", "-A")
    git(author, "commit", "-qm", message)
    git(author, "push", "-q", "origin", "main")
    return git(author, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    """(папка бота, папка разработчика)"""
    hub, author, bot = tmp_path / "hub.git", tmp_path / "author", tmp_path / "bot"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(hub))
    git(tmp_path, "clone", "-q", str(hub), str(author))
    git(author, "checkout", "-qB", "main")
    (author / "sibot").mkdir()
    (author / "sibot" / "__init__.py").touch()
    (author / "requirements.txt").touch()
    (author / ".gitignore").write_text(".env\ndata/\n__pycache__/\n")
    push(author, "x = 1\n", "Первая")
    git(tmp_path, "clone", "-q", str(hub), str(bot))
    (bot / ".env").write_text("BOT_TOKEN=секрет", "utf-8")
    (bot / "data").mkdir()
    (bot / "data" / "admins.json").write_text("{}")
    return bot, author


async def test_check_and_install(repo):
    bot, author = repo
    up = Updater(bot)
    assert not (await up.check()).log
    new = push(author, "x = 2\n", "Вторая <версия>")
    news = await up.check()
    assert news.log == ["Вторая <версия>"] and news.target == new
    await up.install(news.target)
    assert git(bot, "rev-parse", "HEAD") == new and (bot / "sibot" / "__main__.py").read_text() == "x = 2\n"
    assert "секрет" in (bot / ".env").read_text("utf-8") and (bot / "data" / "admins.json").exists()


async def test_broken_version_rolls_back(repo):
    bot, author = repo
    old = git(bot, "rev-parse", "HEAD")
    push(author, "import net_takogo_modulya\n", "Сломанная")
    up = Updater(bot)
    with pytest.raises(UpdateError, match="вернул прежнюю"):
        await up.install((await up.check()).target)
    assert git(bot, "rev-parse", "HEAD") == old and (bot / "sibot" / "__main__.py").read_text() == "x = 1\n"


async def test_local_edits_are_kept(repo, tmp_path):
    bot, author = repo
    push(author, "x = 2\n", "Вторая")
    (bot / "sibot" / "__main__.py").write_text("моё = 1\n", "utf-8")
    up = Updater(bot)
    with pytest.raises(UpdateError, match="свои правки"):
        await up.install((await up.check()).target)
    assert "моё" in (bot / "sibot" / "__main__.py").read_text("utf-8")
    with pytest.raises(UpdateError, match="Docker"):
        await Updater(tmp_path).check()


async def test_buttons_and_rights(repo, tmp_path):
    bot, author = repo
    world, hub, src = owned(tmp_path)
    restarted = []
    hub.updater, hub.restart = Updater(bot), lambda chat, text: restarted.append((chat, text))
    push(author, "x = 2\n", "Новое <b>")
    await world.write(GUEST, "/update")
    assert "только владелец и админы" in heard(world, GUEST)
    await accept(world)
    await world.write(ADMIN, "/update")
    screen = world.screen(ADMIN)
    assert "Новое <b>" in screen.text
    data = next(b.callback_data for b in buttons(screen) if "Обновить" in b.text)
    await world.click(GUEST, screen, data)
    await world.click(GUEST, screen, "a:restart::")
    assert not restarted
    players = people(1)
    game = await lobby(world, hub, src, players)
    await begin(world, game, HOST)
    await world.click(ADMIN, screen, data)
    assert not restarted and "идёт игра" in world.popups[-1][1]
    game.task.cancel()
    hub.forget(game)
    await world.click(ADMIN, screen, data)
    assert restarted[0][0] == ADMIN.id and (bot / "sibot" / "__main__.py").read_text() == "x = 2\n"
    await world.write(OWNER, "/admin")
    await world.press(OWNER, "Перезапустить")
    assert restarted[1][0] == OWNER.id


def test_supervisor_restarts_only_when_asked(tmp_path):
    """Код 75 — запустить снова, обычный выход и ошибка на старте — нет."""
    (tmp_path / "sibot").mkdir()
    (tmp_path / "sibot" / "__init__.py").touch()
    (tmp_path / "sibot" / "__main__.py").write_text(
        "import pathlib, sys\np = pathlib.Path('n'); n = int(p.read_text()) if p.exists() else 0\n"
        "p.write_text(str(n + 1)); sys.exit([75, 75, 3][n])\n")
    code = "import sys, runpy; s = runpy.run_path(sys.argv[1])['supervise']; sys.exit(s())"
    done = subprocess.run([sys.executable, "-c", code, update.__file__], cwd=tmp_path, timeout=30,
                          env={k: v for k, v in os.environ.items() if k != update.CHILD})
    assert done.returncode == 3 and (tmp_path / "n").read_text() == "3"


async def test_back_to_admin_menu(repo, tmp_path):
    """«← Назад» с экранов обновления есть только у владельца: меню /admin — его."""
    bot, author = repo
    world, hub, _ = owned(tmp_path)
    await accept(world)
    hub.updater = Updater(bot)
    for prepare in (lambda: None, lambda: push(author, "x = 2\n", "Вторая"), lambda: setattr(hub, "updater", Updater(tmp_path))):
        prepare()  # последняя версия, есть обновление, ошибка
        await world.write(OWNER, "/update")
        assert "Ты владелец" in await world.press(OWNER, "← Назад")
        await world.press(OWNER, "Проверить обновления")
        assert "Ты владелец" in await world.press(OWNER, "← Назад")
        await world.write(ADMIN, "/update")
        assert not any("Назад" in b.text for b in buttons(world.screen(ADMIN)))
    before = world.screen(ADMIN).text
    await world.click(ADMIN, world.screen(ADMIN), "a:admin::")
    assert world.screen(ADMIN).text == before


async def test_back_after_failed_install(repo, tmp_path):
    bot, author = repo
    world, hub, _ = owned(tmp_path)
    hub.updater, hub.restart = Updater(bot), lambda chat, text: None
    push(author, "x = 2\n", "Вторая")
    (bot / "sibot" / "__main__.py").write_text("моё = 1\n", "utf-8")
    await world.write(OWNER, "/update")
    assert "свои правки" in await world.press(OWNER, "Обновить")
    assert "Ты владелец" in await world.press(OWNER, "← Назад")
