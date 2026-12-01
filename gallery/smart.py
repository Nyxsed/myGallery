"""Умные коллекции: сохранённые фильтры. Состав не хранится — он считается при открытии.

Транзакции и проверку параметров обеспечивает вызывающий.
"""

import json
import sqlite3

from gallery.db import utcnow
from gallery.userdata import InvalidInput, NameTaken, clean_name


def load_all(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT id, name, params FROM smart_collections").fetchall()
    return [
        {"id": row["id"], "name": row["name"], "params": json.loads(row["params"])}
        for row in sorted(rows, key=lambda r: r["name"].lower())
    ]


def exists(conn: sqlite3.Connection, smart: int) -> bool:
    row = conn.execute("SELECT 1 FROM smart_collections WHERE id = ?", (smart,)).fetchone()
    return row is not None


def _name(conn: sqlite3.Connection, text: str, own_id: int | None = None) -> str:
    name = clean_name(text, "имя умной коллекции")
    # Сравнение в Python: lower() в SQLite не понимает кириллицу.
    for row in conn.execute("SELECT id, name FROM smart_collections"):
        if row["id"] != own_id and row["name"].lower() == name.lower():
            raise NameTaken(f"умная коллекция «{row['name']}» уже есть")
    return name


def create(conn: sqlite3.Connection, name: str, params: dict[str, str]) -> int:
    if not params:
        raise InvalidInput("нечего сохранять: сначала задай фильтры")
    values = (_name(conn, name), json.dumps(params, ensure_ascii=False), utcnow())
    return conn.execute(
        "INSERT INTO smart_collections (name, params, created_at) VALUES (?, ?, ?)", values
    ).lastrowid


def rename(conn: sqlite3.Connection, smart: int, name: str) -> None:
    conn.execute(
        "UPDATE smart_collections SET name = ? WHERE id = ?", (_name(conn, name, smart), smart)
    )


def delete(conn: sqlite3.Connection, smart: int) -> None:
    """Удаляется только сохранённый фильтр; картинки и их данные остаются."""
    conn.execute("DELETE FROM smart_collections WHERE id = ?", (smart,))
