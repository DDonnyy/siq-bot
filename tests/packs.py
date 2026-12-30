"""Маленькие .siq для тестов — старый (v4) и новый (v5) формат, с настоящими медиа."""
from __future__ import annotations

import io
import subprocess
import zipfile
from pathlib import Path
from urllib.parse import quote

from PIL import Image

NS = "https://github.com/VladimirKhil/SI/blob/master/assets/siq_5.xsd"


def media(folder: Path) -> dict[str, bytes]:
    folder.mkdir(parents=True, exist_ok=True)
    video, audio = folder / "v.webm", folder / "a.mp3"
    if not audio.exists():
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=161x91:d=1:r=10",
                        "-c:v", "libvpx", str(video)], check=True)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=2", str(audio)], check=True)
    pic = io.BytesIO()
    Image.effect_noise((800, 400), 60).convert("RGBA").save(pic, "PNG")
    return {f"Images/{quote('Ответ Омела.png')}": pic.getvalue(), "Video/v.webm": video.read_bytes(),
            "Audio/a.mp3": audio.read_bytes()}


def write(path: Path, xml: str, files: dict[str, bytes] | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("content.xml", xml)
        for name, data in (files or {}).items():
            z.writestr(name, data)
    return path


def text(value: str) -> str:
    return f'<item>{value}</item>'


def ref(kind: str, name: str, wait: bool = True) -> str:
    return f'<item type="{kind}" isRef="True"{"" if wait else " waitForFinish=" + chr(34) + "False" + chr(34)}>{name}</item>'


def question(price: int, content: str, right: str, kind: str = "", params: str = "", answer: str = "") -> str:
    kind = f' type="{kind}"' if kind else ""
    answer = f'<param name="answer" type="content">{answer}</param>' if answer else ""
    return (f'<question price="{price}"{kind}><params><param name="question" type="content">{content}</param>'
            f'{params}{answer}</params><right><answer>{right}</answer></right></question>')


def pack(path: Path, *rounds: list[str], final: list[str] = (), files=None) -> Path:
    def rnd(name: str, kind: str, themes: list[tuple[str, str]]) -> str:
        body = "".join(f'<theme name="{t}"><questions>{q}</questions></theme>' for t, q in themes)
        return f'<round name="{name}"{kind}><themes>{body}</themes></round>'
    body = "".join(rnd(f"Р{i}", "", [("Тема &amp; &lt;1&gt;", "".join(qs))]) for i, qs in enumerate(rounds))
    if final:
        body += rnd("Финал", ' type="final"', [(f"Ф{i}", q) for i, q in enumerate(final)])
    return write(path, f'<?xml version="1.0"?><package name="Тест" version="5" xmlns="{NS}"><rounds>{body}</rounds></package>', files)
