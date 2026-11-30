"""Реестр этапов обработки и их версий.

Изменил алгоритм этапа — подними его версию: все картинки пересчитаются.
Новые этапы добавляются сюда по мере реализации.
"""

import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass

from gallery.db import transaction, utcnow
from gallery.walk import join_path

STAGES: dict[str, str] = {
    "thumbs": "1",
    "metrics": "1",
    "tag": "1",  # полная версия включает имя модели, см. version_of
}

# Сложность пересчитывается целиком, без stage_runs: версия хранится в таблице difficulty.
DIFFICULTY_VERSION = "1"

# Условие «картинка доступна для обработки»; таблица images под алиасом i.
ACTIVE = """
    i.status = 'ok'
    AND EXISTS (SELECT 1 FROM files f WHERE f.image_id = i.id AND f.missing_since IS NULL)
"""


@dataclass(frozen=True)
class StageStatus:
    name: str
    version: str
    done: int
    pending: int
    errors: int


def version_of(stage: str, variant: str | None = None) -> str:
    """Версия этапа; variant — например, имя модели: её смена даёт новую версию."""
    return f"{STAGES[stage]}:{variant}" if variant else STAGES[stage]


def pending(conn: sqlite3.Connection, stage: str, version: str | None = None) -> Iterator[int]:
    """Картинки ok с доступным файлом и без stage_runs текущей версии."""
    rows = conn.execute(
        f"""SELECT i.id FROM images i WHERE {ACTIVE}
            AND NOT EXISTS (SELECT 1 FROM stage_runs s
                WHERE s.image_id = i.id AND s.stage = ? AND s.version = ?)
            ORDER BY i.id""",
        (stage, version or STAGES[stage]),
    ).fetchall()
    return (row[0] for row in rows)


def active(conn: sqlite3.Connection) -> Iterator[int]:
    """Все картинки ok с доступным файлом, независимо от состояния этапов."""
    rows = conn.execute(f"SELECT i.id FROM images i WHERE {ACTIVE} ORDER BY i.id").fetchall()
    return (row[0] for row in rows)


def live_paths(conn: sqlite3.Connection, image_id: int) -> tuple[str, ...]:
    """Полные пути ко всем непропавшим файлам картинки."""
    rows = conn.execute(
        """SELECT root, rel_path FROM files
           WHERE image_id = ? AND missing_since IS NULL ORDER BY id""",
        (image_id,),
    )
    return tuple(join_path(row["root"], row["rel_path"]) for row in rows)


def mark_done(
    conn: sqlite3.Connection, image_id: int, stage: str, version: str | None = None
) -> None:
    _record(conn, image_id, stage, None, version)


def mark_error(
    conn: sqlite3.Connection,
    image_id: int,
    stage: str,
    message: str,
    version: str | None = None,
) -> None:
    _record(conn, image_id, stage, message, version)


def reset_errors(conn: sqlite3.Connection, stage: str, version: str | None = None) -> int:
    """Возвращает картинки с ошибкой этапа в очередь."""
    cursor = conn.execute(
        "DELETE FROM stage_runs WHERE stage = ? AND version = ? AND error IS NOT NULL",
        (stage, version or STAGES[stage]),
    )
    return cursor.rowcount


def reset(
    conn: sqlite3.Connection, stage: str, image_ids: list[int], version: str | None = None
) -> None:
    """Снимает отметки этапа: картинки считаются необработанными.

    Без version удаляются отметки всех версий, с version — только этой.
    """
    sql = "DELETE FROM stage_runs WHERE image_id = ? AND stage = ?"
    extra: tuple[str, ...] = ()
    if version:
        sql, extra = sql + " AND version = ?", (version,)
    with transaction(conn):
        conn.executemany(sql, [(image_id, stage, *extra) for image_id in image_ids])


def done_count(conn: sqlite3.Connection, stage: str, version: str) -> int:
    """Доступные картинки, успешно обработанные этой версией этапа."""
    return _counts(conn, stage, version)[0]


def status(conn: sqlite3.Connection, versions: dict[str, str] | None = None) -> list[StageStatus]:
    """versions заменяет версии этапов, зависящих от настроек (модель тегов)."""
    result = []
    for stage in STAGES:
        version = (versions or {}).get(stage, STAGES[stage])
        done, errors = _counts(conn, stage, version)
        waiting = sum(1 for _ in pending(conn, stage, version))
        result.append(StageStatus(stage, version, done, waiting, errors))
    return result


def _counts(conn: sqlite3.Connection, stage: str, version: str) -> tuple[int, int]:
    done, errors = conn.execute(
        f"""SELECT COALESCE(SUM(s.error IS NULL), 0), COALESCE(SUM(s.error IS NOT NULL), 0)
            FROM stage_runs s JOIN images i ON i.id = s.image_id
            WHERE s.stage = ? AND s.version = ? AND {ACTIVE}""",
        (stage, version),
    ).fetchone()
    return done, errors


def _record(
    conn: sqlite3.Connection, image_id: int, stage: str, error: str | None, version: str | None
) -> None:
    conn.execute(
        """INSERT OR REPLACE INTO stage_runs (image_id, stage, version, done_at, error)
           VALUES (?, ?, ?, ?, ?)""",
        (image_id, stage, version or STAGES[stage], utcnow(), error),
    )
