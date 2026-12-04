"""Private image upload validation and path isolation."""

from __future__ import annotations

import uuid
from pathlib import Path


SIGNATURES = {
    ".png": lambda data: data.startswith(b"\x89PNG\r\n\x1a\n"),
    ".jpg": lambda data: data.startswith(b"\xff\xd8\xff"),
    ".jpeg": lambda data: data.startswith(b"\xff\xd8\xff"),
    ".webp": lambda data: data.startswith(b"RIFF") and data[8:12] == b"WEBP",
    ".gif": lambda data: data.startswith((b"GIF87a", b"GIF89a")),
}


def save_image(upload, root: str | Path, *, area: str) -> str:
    """Store an image under a generated name and return its relative path."""
    extension = Path(upload.filename or "").suffix.lower()
    check = SIGNATURES.get(extension)
    if check is None:
        raise ValueError("Можно загрузить PNG, JPEG, WEBP или GIF.")
    header = upload.stream.read(16)
    upload.stream.seek(0)
    if not check(header):
        raise ValueError("Содержимое файла не совпадает с форматом изображения.")
    if area not in {"profiles", "works", "private/chat", "private/tickets"}:
        raise ValueError("Недопустимый каталог загрузки.")
    relative = Path(area) / f"{uuid.uuid4().hex}{extension}"
    destination = Path(root).resolve() / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    upload.save(destination)
    return relative.as_posix()
