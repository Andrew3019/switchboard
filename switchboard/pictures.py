"""Pictures a person puts in a text box on `sb web`, kept where every agent may read them."""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
import time
from pathlib import Path
from typing import Optional

from . import config

MAX_BYTES = 10_000_000
MAX_BODY = MAX_BYTES * 4 // 3 + 1000
KEPT_FOR = 30 * 86400
NAME = re.compile(r"[0-9a-f]{16}\.(?:png|jpg|gif|webp)")
MARK = re.compile(rf"\[picture ({NAME.pattern})\]")


def folder() -> Path:
    return Path(config.setting("paths.user_state")).expanduser() / "pictures"


def _kind(data: bytes) -> Optional[str]:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    return "webp" if data[:4] == b"RIFF" and data[8:12] == b"WEBP" else None


def save(encoded: object) -> dict:
    """Keep one picture, sent as base64, and drop those older than KEPT_FOR. -> {ok, name}"""
    try:
        data = base64.b64decode(encoded if isinstance(encoded, str) else "", validate=True)
    except (binascii.Error, ValueError):
        data = b""
    kind = _kind(data)
    if kind is None:
        return {"ok": False, "error": "Only PNG, JPEG, GIF and WebP pictures can be added."}
    if len(data) > MAX_BYTES:
        return {"ok": False, "error": "That picture is over 10 MB."}
    where = folder()
    name = f"{hashlib.sha256(data).hexdigest()[:16]}.{kind}"
    part = where / f"{name}.{os.urandom(4).hex()}.part"
    try:
        where.mkdir(mode=0o700, parents=True, exist_ok=True)
        for old in where.iterdir():
            if old.stat().st_mtime < time.time() - KEPT_FOR:
                old.unlink(missing_ok=True)
        part.write_bytes(data)
        part.replace(where / name)
    except OSError as e:
        return {"ok": False, "error": f"The picture was not saved: {e}"}
    return {"ok": True, "name": name}


def find(name: str) -> Optional[Path]:
    path = folder() / name
    return path if NAME.fullmatch(name) and path.is_file() else None


def with_paths(text: str) -> str:
    """The text with each `[picture <name>]` naming the file, so an agent can open it."""
    def full(m: re.Match) -> str:
        path = find(m[1])
        return f"[picture {path}]" if path else m[0]
    return MARK.sub(full, text)
