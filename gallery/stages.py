"""Реестр этапов обработки и их версий.

Изменил алгоритм этапа — подними его версию: все картинки пересчитаются.
Новые этапы добавляются сюда по мере реализации.
"""

import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass

from gallery.db import utcnow

STAGES: dict[str, str] = {
    "thumbs": "1",
}

_ACTIVE = """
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


def pending(conn: sqlite3.Connection, stage: str) -> Iterator[int]:
    """Картинки ok с доступным файлом и без stage_runs текущей версии."""
    rows = conn.execute(
        f"""SELECT i.id FROM images i WHERE {_ACTIVE}
            AND NOT EXISTS (SELECT 1 FROM stage_runs s
                WHERE s.image_id = i.id AND s.stage = ? AND s.version = ?)
            ORDER BY i.id""",
        (stage, STAGES[stage]),
    ).fetchall()
    return (row[0] for row in rows)


def mark_done(conn: sqlite3.Connection, image_id: int, stage: str) -> None:
    _record(conn, image_id, stage, None)


def mark_error(conn: sqlite3.Connection, image_id: int, stage: str, message: str) -> None:
    _record(conn, image_id, stage, message)


def reset_errors(conn: sqlite3.Connection, stage: str) -> int:
    """Возвращает картинки с ошибкой этапа в очередь."""
    cursor = conn.execute(
        "DELETE FROM stage_runs WHERE stage = ? AND version = ? AND error IS NOT NULL",
        (stage, STAGES[stage]),
    )
    return cursor.rowcount


def status(conn: sqlite3.Connection) -> list[StageStatus]:
    result = []
    for stage, version in STAGES.items():
        done, errors = conn.execute(
            f"""SELECT COALESCE(SUM(s.error IS NULL), 0), COALESCE(SUM(s.error IS NOT NULL), 0)
                FROM stage_runs s JOIN images i ON i.id = s.image_id
                WHERE s.stage = ? AND s.version = ? AND {_ACTIVE}""",
            (stage, version),
        ).fetchone()
        waiting = sum(1 for _ in pending(conn, stage))
        result.append(StageStatus(stage, version, done, waiting, errors))
    return result


def _record(conn: sqlite3.Connection, image_id: int, stage: str, error: str | None) -> None:
    conn.execute(
        """INSERT OR REPLACE INTO stage_runs (image_id, stage, version, done_at, error)
           VALUES (?, ?, ?, ?, ?)""",
        (image_id, stage, STAGES[stage], utcnow(), error),
    )
