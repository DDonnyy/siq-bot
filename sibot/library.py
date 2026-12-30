"""Библиотека паков на диске: импорт, конвертация медиа под Телеграм, кэш file_id."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Awaitable, Callable

from PIL import Image

from .pack import Archive, Item, Pack, PackError

log = logging.getLogger(__name__)
MAX_UPLOAD = 49 * 1024 * 1024  # лимит Bot API на отправку
Progress = Callable[[int, int], Awaitable[None]]


@dataclass
class Media:
    path: str
    kind: str  # photo | animation | video | voice
    duration: float = 0.0
    width: int = 0
    height: int = 0


async def _run(*args: str, timeout: float = 600) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except BaseException:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise
    if proc.returncode:
        raise RuntimeError(f"{args[0]}: {err.decode(errors='replace')[-400:]}")
    return out


async def _probe(path: Path) -> tuple[float, int, int]:
    data = json.loads(await _run(
        "ffprobe", "-v", "error", "-protocol_whitelist", "file", "-show_entries",
        "format=duration:stream=codec_type,width,height", "-of", "json", str(path), timeout=60))
    video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
    try:
        duration = float(data.get("format", {}).get("duration", 0))
    except ValueError:
        duration = 0.0
    return duration, video.get("width", 0), video.get("height", 0)


def _image(src: Path, dst: Path) -> tuple[int, int] | None:
    """Картинка → JPEG, который примет sendPhoto. None — это анимация."""
    with Image.open(src) as im:
        if getattr(im, "n_frames", 1) > 1 and im.format in ("GIF", "WEBP"):
            return None
        ratio = max(im.size) / max(1, min(im.size))
        if im.format == "JPEG" and max(im.size) <= 2560 and ratio < 20 and im.mode == "RGB" \
                and not im.getexif() and src.stat().st_size < 5_000_000:
            shutil.copyfile(src, dst)
            return im.size
        from PIL import ImageOps
        im = ImageOps.exif_transpose(im)
        if im.mode in ("RGBA", "LA", "P", "PA"):
            rgba = im.convert("RGBA")
            im = Image.new("RGB", rgba.size, "white")
            im.paste(rgba, mask=rgba.getchannel("A"))
        im = im.convert("RGB")
        im.thumbnail((2560, 2560), Image.LANCZOS)
        if max(im.size) / min(im.size) >= 19:  # Телеграм не берёт слишком вытянутые
            side = max(im.size) // 18
            canvas = Image.new("RGB", (max(im.width, side), max(im.height, side)), "white")
            canvas.paste(im, ((canvas.width - im.width) // 2, (canvas.height - im.height) // 2))
            im = canvas
        im.save(dst, "JPEG", quality=90)
        return im.size


async def _convert(src: Path, kind: str, base: Path) -> Media:
    if kind == "image":
        dst = base.with_suffix(".jpg")
        size = await asyncio.to_thread(_image, src, dst)
        if size:
            return Media(dst.name, "photo", 0, *size)
    if kind == "audio":
        dst = base.with_suffix(".ogg")
        await _run("ffmpeg", "-v", "error", "-y", "-protocol_whitelist", "file", "-i", str(src),
                   "-map", "0:a:0", "-map_metadata", "-1", "-c:a", "libopus", "-b:a", "96k", str(dst))
        return Media(dst.name, "voice", (await _probe(dst))[0])
    dst = base.with_suffix(".mp4")
    await encode_video(src, dst, sound=kind == "video", limit=MAX_UPLOAD)
    return Media(dst.name, "video" if kind == "video" else "animation", *await _probe(dst))


async def encode_video(src: Path, dst: Path, sound: bool, limit: int, cut: list[str] | None = None) -> None:
    """Видео и гифки → H.264/AAC: AV1/VP9 на части телефонов в Телеграме не играет."""
    audio = ["-map", "0:a:0?", "-c:a", "aac", "-b:a", "128k", "-ac", "2"] if sound else ["-an"]
    for crf, side in ((24, 1280), (30, 854), (36, 640), (42, 480)):
        await _run("ffmpeg", "-v", "error", "-y", "-protocol_whitelist", "file", *(cut or []), "-i", str(src),
                   "-map", "0:v:0", *audio, "-map_metadata", "-1", "-map_chapters", "-1", "-vf",
                   f"scale='min({side},iw)':'min({side},ih)':force_original_aspect_ratio=decrease:force_divisible_by=2",
                   "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-pix_fmt", "yuv420p",
                   "-movflags", "+faststart", str(dst))
        if dst.stat().st_size <= limit:
            return
    raise RuntimeError("видео не помещается в лимит")


class StoredPack:
    """Подготовленный к игре пак."""

    def __init__(self, folder: Path):
        self.folder, self.id = folder, folder.name
        meta = json.loads((folder / "meta.json").read_text("utf-8"))
        self.media = {k: Media(**v) for k, v in meta["media"].items()}
        self.failed: list[str] = meta["failed"]
        with Archive(folder / "pack.siq") as archive:
            self.pack: Pack = archive.pack
            self._refs = {(i.type, i.value): archive.find(i) for i in archive.pack.items() if i.is_ref}
        self._ids_path = folder / "file_ids.json"
        try:
            self.file_ids: dict[str, str] = json.loads(self._ids_path.read_text("utf-8"))
        except (OSError, ValueError):
            self.file_ids = {}

    def get(self, item: Item) -> Media | None:
        return self.media.get(self._refs.get((item.type, item.value)) or "")

    def path(self, media: Media) -> Path:
        return self.folder / "media" / media.path

    def remember(self, key: str, file_id: str) -> None:
        if self.file_ids.get(key) != file_id:
            self.file_ids[key] = file_id
            self._ids_path.write_text(json.dumps(self.file_ids), "utf-8")


class Library:
    def __init__(self, data: Path, inbox: Path):
        self.root, self.inbox = data / "packs", inbox
        self.root.mkdir(parents=True, exist_ok=True)
        self.inbox.mkdir(parents=True, exist_ok=True)
        self._locks: dict[str, asyncio.Lock] = {}
        self._loaded: dict[str, StoredPack] = {}

    def list(self) -> list[tuple[str, str]]:
        """[(id, название)] готовых паков, новые первыми."""
        found = []
        for meta in self.root.glob("*/meta.json"):
            try:
                found.append((meta.stat().st_mtime, meta.parent.name, json.loads(meta.read_text("utf-8"))["name"]))
            except (OSError, ValueError, KeyError):
                continue
        return [(i, n) for _, i, n in sorted(found, reverse=True)]

    def inbox_files(self) -> list[Path]:
        """.siq, которые положили в папку packs/ и ещё не импортировали."""
        done = {}
        try:
            done = json.loads((self.root / "inbox.json").read_text("utf-8"))
        except (OSError, ValueError):
            pass
        return [p for p in sorted(self.inbox.glob("*.siq")) if done.get(p.name) != self._stamp(p)]

    @staticmethod
    def _stamp(path: Path) -> str:
        st = path.stat()
        return f"{st.st_size}-{st.st_mtime_ns}"

    def load(self, pack_id: str) -> StoredPack:
        if pack_id not in self._loaded:
            self._loaded[pack_id] = StoredPack(self.root / Path(pack_id).name)
        return self._loaded[pack_id]

    def remove(self, pack_id: str) -> None:
        self._loaded.pop(pack_id, None)
        shutil.rmtree(self.root / Path(pack_id).name, ignore_errors=True)

    async def add(self, src: Path, progress: Progress | None = None) -> StoredPack:
        """Импортирует .siq. Повторный импорт того же файла мгновенный."""
        def digest() -> str:
            with src.open("rb") as f:
                return hashlib.file_digest(f, "sha256").hexdigest()[:16]
        pack_id = await asyncio.to_thread(digest)
        async with self._locks.setdefault(pack_id, asyncio.Lock()):
            folder = self.root / pack_id
            if not (folder / "meta.json").exists():
                await self._import(src, folder, progress)
        if src.parent == self.inbox:
            path = self.root / "inbox.json"
            try:
                done = json.loads(path.read_text("utf-8"))
            except (OSError, ValueError):
                done = {}
            done[src.name] = self._stamp(src)
            path.write_text(json.dumps(done, ensure_ascii=False), "utf-8")
        return self.load(pack_id)

    async def _import(self, src: Path, folder: Path, progress: Progress | None) -> None:
        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            raise PackError("На сервере не установлен ffmpeg — без него медиа не подготовить.")
        archive = await asyncio.to_thread(Archive, src)
        try:
            media_dir, raw_dir = folder / "media", folder / "raw"
            shutil.rmtree(folder, ignore_errors=True)
            media_dir.mkdir(parents=True)
            raw_dir.mkdir()
            wanted: dict[str, str] = {}
            failed: list[str] = []
            for item in archive.pack.items():
                if item.is_ref and item.type in ("image", "audio", "video"):
                    name = archive.find(item)
                    if name:
                        wanted[name] = item.type
                    elif item.value not in failed:
                        failed.append(item.value)
            media: dict[str, Media] = {}
            done, limit = 0, asyncio.Semaphore(max(1, min(4, (os.cpu_count() or 2) // 2)))

            async def work(index: int, name: str, kind: str) -> None:
                nonlocal done
                async with limit:
                    # Имена нейтральные: в исходных часто прямо написан ответ.
                    raw = raw_dir / f"{index}{Path(name).suffix[:8]}"
                    try:
                        await asyncio.to_thread(lambda: raw.write_bytes(archive.zip.read(name)))
                        media[name] = await _convert(raw, kind, media_dir / f"{index:04d}")
                    except Exception as e:  # один битый файл не должен ронять весь пак
                        log.warning("медиа %s: %s", name, e)
                        failed.append(name)
                    finally:
                        raw.unlink(missing_ok=True)
                    done += 1
                    if progress:
                        await progress(done, len(wanted))

            async with asyncio.TaskGroup() as tasks:
                for i, (name, kind) in enumerate(wanted.items()):
                    tasks.create_task(work(i, name, kind))
            shutil.rmtree(raw_dir, ignore_errors=True)
            await asyncio.to_thread(shutil.copyfile, src, folder / "pack.siq")
            tmp = folder / "meta.tmp"
            tmp.write_text(json.dumps({
                "name": archive.pack.name, "added": time.time(), "failed": failed,
                "media": {k: asdict(v) for k, v in media.items()},
            }, ensure_ascii=False), "utf-8")
            tmp.replace(folder / "meta.json")
        finally:
            archive.close()
