"""Паки по ссылке с Яндекс Диска и Google Диска: лимиты Телеграма на размер тут не действуют."""
from __future__ import annotations

import asyncio
import re
import shutil
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

import aiohttp

from .pack import PackError

MB = 1024 * 1024
LIMIT = 2000 * MB  # больше бот не распакует, см. pack.MAX_UNPACKED
RESERVE = 1024 * MB  # столько места на диске оставляем в любом случае
YANDEX_API = "https://cloud-api.yandex.net/v1/disk/public/resources"
GOOGLE = "https://drive.usercontent.google.com/download"
YANDEX_LINKS = {"disk.yandex.ru", "disk.yandex.com", "disk.yandex.by", "disk.yandex.kz", "disk.360.yandex.ru", "yadi.sk"}
GOOGLE_LINKS = {"drive.google.com", "docs.google.com", "drive.usercontent.google.com"}
SOURCES = (".yandex.ru", ".yandex.net", ".googleusercontent.com", "drive.usercontent.google.com")  # откуда качаем
TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=20, sock_read=60)
Progress = Callable[[int, int], Awaitable[None]]
_slots = asyncio.Semaphore(2)


def parse(text: str | None) -> tuple[str, dict] | None:
    """Сообщение из одной ссылки на диск → (сервис, параметры запроса). Остальное — None."""
    text = (text or "").strip()
    if not re.fullmatch(r"https?://\S+", text):
        return None
    try:
        url = urlsplit(text)
        host = url.hostname or ""
    except ValueError:
        return None
    parts = [unquote(p) for p in url.path.split("/") if p]
    if host in YANDEX_LINKS and len(parts) >= 2 and parts[0] in ("d", "i"):
        params = {"public_key": f"https://{host}/{parts[0]}/{parts[1]}"}
        if len(parts) > 2:  # файл внутри открытой папки
            params["path"] = "/" + "/".join(parts[2:])
        return "yandex", params
    if host in GOOGLE_LINKS:
        query = parse_qs(url.query)
        found = re.search(r"/file/(?:u/\d+/)?d/([\w-]+)", url.path)
        ident = found[1] if found else query.get("id", [""])[0]
        if re.fullmatch(r"[\w-]{10,}", ident):
            key = {"resourcekey": query["resourcekey"][0]} if "resourcekey" in query else {}
            return "google", {"id": ident, "export": "download", "confirm": "t"} | key
    return None


def allowed(url: str) -> bool:
    """Перенаправить могут только внутрь того же сервиса, а не, например, в домашнюю сеть."""
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.port in (None, 443) and \
        any(parts.hostname == s or s[0] == "." and (parts.hostname or "").endswith(s) for s in SOURCES)


async def fetch(link: tuple[str, dict], target: Path, progress: Progress | None = None) -> None:
    service, params = link
    try:
        async with _slots, aiohttp.ClientSession(timeout=TIMEOUT) as http:
            url = GOOGLE
            if service == "yandex":
                url, params = await _yandex(http, params), {}
            await _download(http, url, params, target, progress)
    except (aiohttp.ClientError, TimeoutError) as e:
        raise PackError("Не получилось скачать по ссылке: связь оборвалась. Попробуй ещё раз.") from e


async def _yandex(http: aiohttp.ClientSession, params: dict) -> str:
    async with http.get(YANDEX_API, params=params) as r:
        if r.status in (403, 404):
            raise PackError("Яндекс Диск не нашёл файл. Проверь, что ссылка целая и доступ по ней открыт.")
        if r.status != 200:
            raise PackError(f"Яндекс Диск не отдал файл (код {r.status}). Попробуй позже.")
        info = await r.json()
    if info.get("type") == "dir":
        raise PackError("Это ссылка на папку. Нужна ссылка на сам файл .siq.")
    if not info.get("file"):
        raise PackError("Яндекс Диск не даёт скачать этот файл: владелец мог запретить скачивание.")
    return info["file"]


async def _download(http: aiohttp.ClientSession, url: str, params: dict, target: Path, progress: Progress | None) -> None:
    for _ in range(6):
        if not allowed(url):
            raise PackError("Файл по ссылке закрыт. Открой доступ «Всем, у кого есть ссылка» и пришли её снова.")
        async with http.get(url, params=params, allow_redirects=False) as r:
            if r.status in (301, 302, 303, 307, 308) and "Location" in r.headers:
                url, params = urljoin(str(r.url), r.headers["Location"]), {}
                continue
            if r.status in (401, 403, 404) or r.status == 200 and r.content_type == "text/html":
                raise PackError("Диск не отдал файл. Проверь, что доступ открыт «Всем, у кого есть ссылка». "
                                "Если открыт, у файла мог кончиться дневной лимит скачиваний.")
            if r.status != 200:
                raise PackError(f"Диск не отдал файл (код {r.status}). Попробуй позже.")
            await _save(r, target, progress)
            return
    raise PackError("Не получилось скачать по ссылке: слишком много перенаправлений.")


async def _save(r: aiohttp.ClientResponse, target: Path, progress: Progress | None) -> None:
    size, done = r.content_length or 0, 0
    too_big = PackError(f"Файл больше {LIMIT // MB} МБ — это слишком.")
    if size > LIMIT:
        raise too_big
    # Кроме самого файла место нужно под распакованные и сжатые медиа.
    if shutil.disk_usage(target.parent).free < size * 3 + RESERVE:
        raise PackError("На компьютере с ботом не хватает места для этого пака.")
    with target.open("wb") as f:
        async for chunk in r.content.iter_chunked(MB):
            done += len(chunk)
            if done > LIMIT:
                raise too_big
            await asyncio.to_thread(f.write, chunk)
            if progress:
                await progress(done, size)
