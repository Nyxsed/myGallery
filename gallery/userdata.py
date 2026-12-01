"""Запись ручных данных: теги, блокировки, флаги, оценки, коллекции.

Всё привязано к image_id (содержимому) и переживает перенос файла. Транзакции и проверку
исключения из выдачи обеспечивает вызывающий.
"""

import re
import sqlite3

from gallery import query
from gallery.config import TaggerConfig
from gallery.db import utcnow

RATING_NAMES = ("general", "sensitive", "questionable", "explicit")
MAX_TAG_LENGTH = 100
MAX_NAME_LENGTH = 100
MAX_NOTE_LENGTH = 4000
FLAG_NAMES = ("hidden", "drawn")
MAX_STARS = 5


class InvalidInput(ValueError):
    """Недопустимое значение от пользователя; текст показывается в интерфейсе."""


class NameTaken(InvalidInput):
    """Коллекция с таким именем уже есть."""


def normalize_tag(text: str) -> str:
    """Имя тега в том же виде, что у модели: нижний регистр и «_» вместо пробелов."""
    name = "_".join(text.lower().split())
    if not name or len(name) > MAX_TAG_LENGTH:
        raise InvalidInput(f"тег: от 1 до {MAX_TAG_LENGTH} символов")
    if name.startswith("-") or "|" in name:
        raise InvalidInput("тег не может начинаться с «-» и содержать «|»")
    if name in RATING_NAMES:
        raise InvalidInput("оценку возраста ставит только модель")
    return name


def add_tag(conn: sqlite3.Connection, image_id: int, name: str) -> None:
    """Ручной тег. Заодно снимает блокировку одноимённого автотега."""
    name = normalize_tag(name)
    unblock_tag(conn, image_id, name)
    exists = conn.execute(
        """SELECT 1 FROM manual_tags m JOIN tags t ON t.id = m.tag_id
           WHERE m.image_id = ? AND t.name = ?""",
        (image_id, name),
    ).fetchone()
    if not exists:
        conn.execute(
            "INSERT INTO manual_tags (image_id, tag_id, added_at) VALUES (?, ?, ?)",
            (image_id, _tag_id(conn, name), utcnow()),
        )


def _tag_id(conn: sqlite3.Connection, name: str) -> int:
    """Тег из словаря модели сохраняет свою категорию; новое имя получает manual."""
    row = conn.execute(
        """SELECT id FROM tags WHERE name = ? AND category != 'rating'
           ORDER BY category != 'general', id""",
        (name,),
    ).fetchone()
    if row:
        return row[0]
    return conn.execute("INSERT INTO tags (name, category) VALUES (?, 'manual')", (name,)).lastrowid


def remove_tag(conn: sqlite3.Connection, tagger: TaggerConfig, image_id: int, name: str) -> None:
    """Убирает эффективный тег: ручной удаляется, автоматический блокируется.

    Тег, которого у картинки не видно, не трогается: лишних блокировок не появляется.
    """
    shown = [t for t in query.effective_tags(conn, tagger, image_id) if t.name == name]
    if not shown:
        return
    if shown[0].category == "rating":
        raise InvalidInput("оценку возраста убрать нельзя")
    conn.execute(
        """DELETE FROM manual_tags WHERE image_id = ?
           AND tag_id IN (SELECT id FROM tags WHERE name = ?)""",
        (image_id, name),
    )
    # Блокируются автотеги всех моделей: после смены модели тег не вернётся.
    conn.execute(
        """INSERT OR IGNORE INTO manual_tag_blocks (image_id, tag_id, added_at)
           SELECT DISTINCT a.image_id, a.tag_id, ? FROM auto_tags a JOIN tags t ON t.id = a.tag_id
           WHERE a.image_id = ? AND t.name = ? AND t.category != 'rating'""",
        (utcnow(), image_id, name),
    )


def unblock_tag(conn: sqlite3.Connection, image_id: int, name: str) -> None:
    conn.execute(
        """DELETE FROM manual_tag_blocks WHERE image_id = ?
           AND tag_id IN (SELECT id FROM tags WHERE name = ?)""",
        (image_id, name),
    )


def blocked_tags(conn: sqlite3.Connection, image_id: int) -> list[str]:
    rows = conn.execute(
        """SELECT DISTINCT t.name FROM manual_tag_blocks b JOIN tags t ON t.id = b.tag_id
           WHERE b.image_id = ? ORDER BY t.name""",
        (image_id,),
    )
    return [row[0] for row in rows]


def set_flags(
    conn: sqlite3.Connection, image_id: int, changes: dict[str, bool | int | str]
) -> None:
    """Меняет только переданные поля: stars (0 — без оценки), hidden, drawn, note.

    Строка без единой отметки удаляется.
    """
    row = conn.execute("SELECT * FROM image_flags WHERE image_id = ?", (image_id,)).fetchone()
    values: dict[str, bool | int | str] = {
        name: bool(row[name]) if row else False for name in FLAG_NAMES
    }
    values["note"] = (row["note"] or "") if row else ""
    values["stars"] = row["stars"] if row else 0
    for name, value in changes.items():
        if name not in values:
            raise InvalidInput(f"неизвестный флаг: {name}")
        values[name] = _flag_value(name, value)
    if not any(values.values()):
        conn.execute("DELETE FROM image_flags WHERE image_id = ?", (image_id,))
        return
    conn.execute(
        """INSERT OR REPLACE INTO image_flags (image_id, stars, hidden, drawn, note)
           VALUES (?, ?, ?, ?, ?)""",
        (
            image_id,
            values["stars"],
            *(int(values[n]) for n in FLAG_NAMES),
            values["note"] or None,
        ),
    )


def _flag_value(name: str, value: bool | int | str) -> bool | int | str:
    if name == "note":
        return _note(value)
    if name != "stars":
        return bool(value)
    if not isinstance(value, int) or not 0 <= value <= MAX_STARS:
        raise InvalidInput(f"звёзды: целое число от 0 до {MAX_STARS}")
    return int(value)


def _note(value: bool | int | str) -> str:
    text = str(value).strip()
    if len(text) > MAX_NOTE_LENGTH:
        raise InvalidInput(f"заметка: не больше {MAX_NOTE_LENGTH} символов")
    return text


def clear_rating(conn: sqlite3.Connection, image_id: int) -> None:
    conn.execute("DELETE FROM ratings WHERE image_id = ?", (image_id,))


def list_collections(conn: sqlite3.Connection, visible: set[int]) -> list[dict]:
    """Число картинок считается только по тем, что есть в выдаче."""
    counts: dict[int, int] = {}
    for collection, image_id in conn.execute(
        "SELECT collection_id, image_id FROM collection_items"
    ):
        if image_id in visible:
            counts[collection] = counts.get(collection, 0) + 1
    rows = conn.execute("SELECT id, name FROM collections").fetchall()
    return [
        {"id": row["id"], "name": row["name"], "count": counts.get(row["id"], 0)}
        for row in sorted(rows, key=lambda r: r["name"].lower())
    ]


def clean_name(text: str, what: str) -> str:
    """Имя коллекции или облака без лишних пробелов."""
    name = re.sub(r"\s+", " ", text).strip()
    if not name or len(name) > MAX_NAME_LENGTH:
        raise InvalidInput(f"{what}: от 1 до {MAX_NAME_LENGTH} символов")
    return name


def _collection_name(conn: sqlite3.Connection, text: str, own_id: int | None = None) -> str:
    name = clean_name(text, "имя коллекции")
    # Сравнение в Python: lower() в SQLite не понимает кириллицу.
    for row in conn.execute("SELECT id, name FROM collections"):
        if row["id"] != own_id and row["name"].lower() == name.lower():
            raise NameTaken(f"коллекция «{row['name']}» уже есть")
    return name


def create_collection(conn: sqlite3.Connection, name: str) -> int:
    return conn.execute(
        "INSERT INTO collections (name, created_at) VALUES (?, ?)",
        (_collection_name(conn, name), utcnow()),
    ).lastrowid


def has_collection(conn: sqlite3.Connection, collection: int) -> bool:
    row = conn.execute("SELECT 1 FROM collections WHERE id = ?", (collection,)).fetchone()
    return row is not None


def rename_collection(conn: sqlite3.Connection, collection: int, name: str) -> None:
    conn.execute(
        "UPDATE collections SET name = ? WHERE id = ?",
        (_collection_name(conn, name, collection), collection),
    )


def delete_collection(conn: sqlite3.Connection, collection: int) -> None:
    """Удаляется только группа; картинки и их данные остаются."""
    conn.execute("DELETE FROM collections WHERE id = ?", (collection,))


def add_to_collection(conn: sqlite3.Connection, collection: int, ids: list[int]) -> None:
    now = utcnow()
    conn.executemany(
        """INSERT OR IGNORE INTO collection_items (collection_id, image_id, added_at)
           VALUES (?, ?, ?)""",
        [(collection, image_id, now) for image_id in ids],
    )


def remove_from_collection(conn: sqlite3.Connection, collection: int, ids: list[int]) -> None:
    conn.executemany(
        "DELETE FROM collection_items WHERE collection_id = ? AND image_id = ?",
        [(collection, image_id) for image_id in ids],
    )


def collections_of(conn: sqlite3.Connection, image_id: int) -> list[int]:
    rows = conn.execute(
        "SELECT collection_id FROM collection_items WHERE image_id = ? ORDER BY collection_id",
        (image_id,),
    )
    return [row[0] for row in rows]
