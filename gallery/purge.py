"""Окончательное удаление давно пропавших картинок. Без apply — только план.

Картинку с ручными данными без include_manual не удаляем: чистятся превью и вычисленные
данные, а строка и пути остаются, чтобы вернувшийся файл получил свои теги обратно.
Файлы в папках коллекции не трогаются никогда.
"""

import os
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from gallery.config import Config
from gallery.db import DERIVED_TABLES, MANUAL_TABLES, transaction
from gallery.thumbs import thumb_path
from gallery.walk import join_path

_UNITS = {"d": "days", "h": "hours", "w": "weeks"}


@dataclass(frozen=True)
class Candidate:
    image_id: int
    sha256: str
    paths: tuple[str, ...]
    has_manual: bool


@dataclass
class PurgePlan:
    delete: list[Candidate] = field(default_factory=list)  # удаляются целиком
    keep: list[Candidate] = field(default_factory=list)  # остаются из-за ручных данных
    stale_paths: list[tuple[int, str]] = field(default_factory=list)  # (file_id, путь)


def parse_age(text: str) -> timedelta:
    match = re.fullmatch(r"(\d+)([dhw])", text.strip().lower())
    if not match:
        raise ValueError(f"Неверный срок «{text}»: примеры 30d, 12h, 2w")
    return timedelta(**{_UNITS[match[2]]: int(match[1])})


def plan_purge(
    conn: sqlite3.Connection, older_than: timedelta, include_manual: bool = False
) -> PurgePlan:
    cutoff = (datetime.now(UTC) - older_than).isoformat(timespec="seconds")
    plan = PurgePlan()
    # Все пути картинки пропали раньше cutoff (или путей не осталось вовсе).
    rows = conn.execute(
        """SELECT i.id, i.sha256 FROM images i
           WHERE NOT EXISTS (SELECT 1 FROM files f WHERE f.image_id = i.id
                   AND (f.missing_since IS NULL OR f.missing_since > :cutoff))
             AND (EXISTS (SELECT 1 FROM files f WHERE f.image_id = i.id)
                   OR i.orphaned_since <= :cutoff)
           ORDER BY i.id""",
        {"cutoff": cutoff},
    ).fetchall()
    for row in rows:
        files = _files_of(conn, row["id"])
        if any(os.path.isfile(path) for path in files):
            continue  # файл вернулся, но scan его ещё не видел
        candidate = Candidate(row["id"], row["sha256"], files, _has_manual(conn, row["id"]))
        if candidate.has_manual and not include_manual:
            plan.keep.append(candidate)
        else:
            plan.delete.append(candidate)
    _plan_stale_paths(conn, cutoff, plan)
    return plan


def apply_purge(conn: sqlite3.Connection, config: Config, plan: PurgePlan) -> None:
    with transaction(conn):
        for candidate in plan.delete:
            conn.execute("DELETE FROM images WHERE id = ?", (candidate.image_id,))
        for candidate in plan.keep:
            for table in DERIVED_TABLES:
                conn.execute(f"DELETE FROM {table} WHERE image_id = ?", (candidate.image_id,))
            conn.execute("UPDATE images SET phash = NULL WHERE id = ?", (candidate.image_id,))
        conn.executemany("DELETE FROM files WHERE id = ?", [(i,) for i, _ in plan.stale_paths])
    # Превью удаляем после COMMIT: при сбое в базе не останется ссылок на удалённое.
    for candidate in (*plan.delete, *plan.keep):
        thumb_path(config.thumbs_dir, candidate.sha256).unlink(missing_ok=True)


def _plan_stale_paths(conn: sqlite3.Connection, cutoff: str, plan: PurgePlan) -> None:
    """Старые пропавшие пути у картинок, которые есть по другому пути."""
    rows = conn.execute(
        """SELECT f.id, f.root, f.rel_path FROM files f
           WHERE f.missing_since <= ? AND EXISTS (SELECT 1 FROM files o
               WHERE o.image_id = f.image_id AND o.missing_since IS NULL)
           ORDER BY f.path_key""",
        (cutoff,),
    )
    for row in rows:
        path = join_path(row["root"], row["rel_path"])
        if not os.path.isfile(path):
            plan.stale_paths.append((row["id"], path))


def _files_of(conn: sqlite3.Connection, image_id: int) -> tuple[str, ...]:
    rows = conn.execute(
        "SELECT root, rel_path FROM files WHERE image_id = ? ORDER BY path_key", (image_id,)
    )
    return tuple(join_path(row["root"], row["rel_path"]) for row in rows)


def _has_manual(conn: sqlite3.Connection, image_id: int) -> bool:
    return any(
        conn.execute(f"SELECT 1 FROM {table} WHERE image_id = ? LIMIT 1", (image_id,)).fetchone()
        for table in MANUAL_TABLES
    )
