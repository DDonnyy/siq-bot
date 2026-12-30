"""Обновление с GitHub и перезапуск. Работает, если папка бота — клон репозитория."""
from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

RESTART = 75  # с этим кодом бот просит запустить себя заново
CHILD = "SIBOT_CHILD"
QUIET = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}


class UpdateError(Exception):
    """Текст можно показать владельцу."""


@dataclass
class News:
    current: str
    target: str
    log: list[str] = field(default_factory=list)


class Updater:
    def __init__(self, root: Path, branch: str = "main"):
        self.root, self.branch = root, branch
        self.lock = asyncio.Lock()

    async def _run(self, *cmd: str, timeout: float = 60) -> str:
        def call() -> subprocess.CompletedProcess:
            return subprocess.run(cmd, cwd=self.root, env=os.environ | QUIET, stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        try:
            done = await asyncio.to_thread(call)
        except FileNotFoundError as e:
            raise UpdateError(f"На компьютере с ботом не найдена программа {cmd[0]}.") from e
        except subprocess.TimeoutExpired as e:
            raise UpdateError("Слишком долго нет ответа. Проверь интернет и попробуй ещё раз.") from e
        if done.returncode:
            lines = (done.stderr or done.stdout).strip().splitlines()
            raise UpdateError(lines[-1][:300] if lines else f"{cmd[0]}: код {done.returncode}")
        return done.stdout.strip()

    async def git(self, *args: str) -> str:
        return await self._run("git", *args)

    async def check(self) -> News:
        if not (self.root / ".git").exists():
            raise UpdateError("Бот запущен не из папки git. В Docker обновляют так: git pull и docker compose up -d --build.")
        await self.git("fetch", "--quiet", "origin", self.branch)
        current, target = await self.git("rev-parse", "HEAD"), await self.git("rev-parse", "FETCH_HEAD")
        log = await self.git("log", "--format=%s", "-n", "15", f"{current}..{target}")
        return News(current, target, log.splitlines())

    async def install(self, target: str) -> None:
        """Ставит ровно ту версию, которую показали. Если она не запускается — возвращает прежнюю."""
        if await self.git("status", "--porcelain", "--untracked-files=no"):
            raise UpdateError("В папке бота есть свои правки кода, обновление их бы затёрло. Сначала сохрани их в git.")
        old = await self.git("rev-parse", "HEAD")
        try:
            await self.git("merge", "--ff-only", "--quiet", target)
        except UpdateError as e:
            raise UpdateError(f"Версии разошлись, сама обновиться не могу: {e}") from e
        try:
            if await self.git("diff", "--name-only", old, target, "--", "requirements.txt"):
                await self._run(sys.executable, "-m", "pip", "install", "-q", "-r", "requirements.txt", timeout=600)
            await self._run(sys.executable, "-c", "import sibot.__main__")
        except UpdateError as e:
            await self.git("reset", "--quiet", "--keep", old)
            raise UpdateError(f"Новая версия не запускается, вернул прежнюю. Причина: {e}") from e


def supervise() -> int:
    """Держит бота запущенным: поднимает его после обновления и после падения."""
    while True:
        started = time.monotonic()
        child = subprocess.Popen([sys.executable, "-m", "sibot"], env=os.environ | {CHILD: "1"})
        # docker stop и systemd шлют сигнал сторожу, а сохранить игры должен бот
        signal.signal(signal.SIGTERM, lambda *_: child.terminate())
        try:
            code = child.wait()
        except KeyboardInterrupt:  # Ctrl+C получил и сам бот, ждём, пока он сохранит игры
            return child.wait()
        except BaseException:
            child.terminate()
            child.wait()
            raise
        if code == RESTART:
            continue
        if code == 0 or time.monotonic() - started < 60:  # остановили или не смог запуститься
            return code
        print(f"Бот упал с кодом {code}, запускаю снова", file=sys.stderr, flush=True)
        time.sleep(5)
