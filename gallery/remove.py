"""Удаление одной картинки целиком: файлы в корнях, превью и все данные в базе.

Единственное место, где программа стирает оригиналы. Вызывается только из веб-интерфейса
после подтверждения пользователя. Удаляются все пути картинки (точные дубли тоже), но только
внутри настроенных корней коллекции.
"""

import os
import sqlite3

from gallery.config import Config
from gallery.thumbs import thumb_path
from gallery.walk import join_path


class RemoveError(OSError):
    """Файл не удалось стереть: в базе ничего не меняем."""


def _inside_roots(path: str, roots: tuple[str, ...]) -> bool:
    key = path.replace("\\", "/").lower()
    return any(key.startswith(root.replace("\\", "/").rstrip("/").lower() + "/") for root in roots)


def delete_files(conn: sqlite3.Connection, config: Config, image_id: int) -> int:
    """Стирает файлы картинки с диска; возвращает, сколько удалено."""
    rows = conn.execute("SELECT root, rel_path FROM files WHERE image_id = ?", (image_id,))
    removed = 0
    for row in rows.fetchall():
        path = join_path(row["root"], row["rel_path"])
        if not _inside_roots(path, config.roots):
            raise RemoveError(f"Путь вне корней коллекции, не трогаю: {path}")
        try:
            os.remove(path)
            removed += 1
        except FileNotFoundError:
            continue
        except OSError as error:
            raise RemoveError(f"Не удалось удалить {path}: {error.strerror or error}") from error
    return removed


def drop_image(conn: sqlite3.Connection, image_id: int) -> None:
    """Убирает картинку из базы; связанные таблицы чистятся каскадом (ON DELETE CASCADE)."""
    conn.execute("DELETE FROM images WHERE id = ?", (image_id,))


def delete_thumb(config: Config, sha256: str) -> None:
    thumb_path(config.thumbs_dir, sha256).unlink(missing_ok=True)
