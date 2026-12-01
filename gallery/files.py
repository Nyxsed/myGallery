"""Запись служебных файлов приложения."""

import os
from pathlib import Path


def write_atomic(path: Path, data: bytes) -> None:
    """Через временный файл рядом: прерывание не оставит обрезанный файл."""
    temporary = path.with_name(f"{path.name}.{os.getpid()}.gallery-tmp")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
