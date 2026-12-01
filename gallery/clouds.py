"""Облака тегов: сохранённые наборы тегов и порядок выдачи по числу совпадений.

В облаке видны картинки, у которых есть не меньше MIN_MATCHES тегов набора; чем больше
совпадений, тем выше картинка. Считаются эффективные теги (см. gallery/query.py).
Транзакции обеспечивает вызывающий.
"""

import json
import sqlite3
from collections.abc import Iterable, Mapping

from gallery.db import utcnow
from gallery.userdata import InvalidInput, NameTaken, clean_name, normalize_tag

MIN_MATCHES = 2
MAX_TAGS = 50

TagIndex = Mapping[int, tuple[tuple[str, str], ...]]  # image_id → пары (имя, категория)


def normalize_tags(names: Iterable[str]) -> list[str]:
    """Имена в виде тегов модели, без повторов, в порядке ввода."""
    result = list(dict.fromkeys(normalize_tag(name) for name in names))
    if not MIN_MATCHES <= len(result) <= MAX_TAGS:
        raise InvalidInput(f"в облаке должно быть от {MIN_MATCHES} до {MAX_TAGS} разных тегов")
    return result


def matches(index: TagIndex, tags: Iterable[str]) -> dict[int, int]:
    """image_id → сколько тегов облака есть у картинки; только прошедшие порог."""
    wanted = set(tags)
    result = {}
    for image_id, pairs in index.items():
        count = sum(1 for name, _ in pairs if name in wanted)
        if count >= MIN_MATCHES:
            result[image_id] = count
    return result


def get_tags(conn: sqlite3.Connection, cloud: int) -> list[str] | None:
    row = conn.execute("SELECT tags FROM tag_clouds WHERE id = ?", (cloud,)).fetchone()
    return json.loads(row["tags"]) if row else None


def load_all(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT id, name, tags FROM tag_clouds").fetchall()
    return [
        {"id": row["id"], "name": row["name"], "tags": json.loads(row["tags"])}
        for row in sorted(rows, key=lambda r: r["name"].lower())
    ]


def _name(conn: sqlite3.Connection, text: str, own_id: int | None = None) -> str:
    name = clean_name(text, "имя облака")
    # Сравнение в Python: lower() в SQLite не понимает кириллицу.
    for row in conn.execute("SELECT id, name FROM tag_clouds"):
        if row["id"] != own_id and row["name"].lower() == name.lower():
            raise NameTaken(f"облако «{row['name']}» уже есть")
    return name


def create(conn: sqlite3.Connection, name: str, tags: Iterable[str]) -> int:
    values = (_name(conn, name), json.dumps(normalize_tags(tags), ensure_ascii=False), utcnow())
    return conn.execute(
        "INSERT INTO tag_clouds (name, tags, created_at) VALUES (?, ?, ?)", values
    ).lastrowid


def update(conn: sqlite3.Connection, cloud: int, name: str, tags: Iterable[str]) -> None:
    conn.execute(
        "UPDATE tag_clouds SET name = ?, tags = ? WHERE id = ?",
        (_name(conn, name, cloud), json.dumps(normalize_tags(tags), ensure_ascii=False), cloud),
    )


def delete(conn: sqlite3.Connection, cloud: int) -> None:
    """Удаляется только набор тегов; картинки и их теги остаются."""
    conn.execute("DELETE FROM tag_clouds WHERE id = ?", (cloud,))
