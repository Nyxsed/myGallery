"""SQLite: подключение, схема и миграции через PRAGMA user_version."""

import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

# Таблицы с ручными данными пользователя: автоматика их не изменяет.
MANUAL_TABLES = ("manual_tags", "manual_tag_blocks", "ratings", "collection_items", "image_flags")
# Таблицы с вычисленными данными: их можно пересчитать заново.
DERIVED_TABLES = ("stage_runs", "auto_tags", "metrics", "difficulty", "embeddings")

_IMAGE_FK = "image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE"
_TAG_FK = "tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE"

_SCHEMA_V1 = [
    """CREATE TABLE images (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sha256 TEXT NOT NULL,
        width INTEGER,
        height INTEGER,
        format TEXT,
        phash INTEGER,
        is_animated INTEGER NOT NULL DEFAULT 0,
        first_seen TEXT NOT NULL,
        orphaned_since TEXT,
        status TEXT NOT NULL DEFAULT 'ok' CHECK (status IN ('ok', 'error')),
        error TEXT
    )""",
    "CREATE UNIQUE INDEX idx_images_sha256 ON images(sha256)",
    """CREATE TABLE scans (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        scope TEXT NOT NULL,
        counters TEXT
    )""",
    f"""CREATE TABLE files (
        id INTEGER PRIMARY KEY,
        {_IMAGE_FK},
        root TEXT NOT NULL,
        rel_path TEXT NOT NULL,
        path_key TEXT NOT NULL,
        size INTEGER NOT NULL,
        mtime_ns INTEGER NOT NULL,
        last_seen_scan INTEGER REFERENCES scans(id),
        missing_since TEXT
    )""",
    "CREATE UNIQUE INDEX idx_files_root_rel ON files(root, rel_path)",
    "CREATE UNIQUE INDEX idx_files_path_key ON files(path_key)",
    "CREATE INDEX idx_files_image ON files(image_id)",
    f"""CREATE TABLE stage_runs (
        {_IMAGE_FK},
        stage TEXT NOT NULL,
        version TEXT NOT NULL,
        done_at TEXT NOT NULL,
        error TEXT,
        PRIMARY KEY (image_id, stage, version)
    )""",
    "CREATE INDEX idx_stage_runs_stage ON stage_runs(stage, version)",
    """CREATE TABLE tags (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        category TEXT NOT NULL,
        UNIQUE (name, category)
    )""",
    f"""CREATE TABLE auto_tags (
        {_IMAGE_FK},
        {_TAG_FK},
        model TEXT NOT NULL,
        score REAL NOT NULL,
        PRIMARY KEY (image_id, tag_id, model)
    )""",
    "CREATE INDEX idx_auto_tags_tag ON auto_tags(tag_id)",
    f"""CREATE TABLE manual_tags (
        {_IMAGE_FK},
        {_TAG_FK},
        added_at TEXT NOT NULL,
        PRIMARY KEY (image_id, tag_id)
    )""",
    f"""CREATE TABLE manual_tag_blocks (
        {_IMAGE_FK},
        {_TAG_FK},
        added_at TEXT NOT NULL,
        PRIMARY KEY (image_id, tag_id)
    )""",
    f"""CREATE TABLE metrics (
        {_IMAGE_FK},
        name TEXT NOT NULL,
        value REAL NOT NULL,
        PRIMARY KEY (image_id, name)
    )""",
    f"""CREATE TABLE difficulty (
        {_IMAGE_FK},
        score REAL NOT NULL,
        level INTEGER NOT NULL CHECK (level BETWEEN 1 AND 5),
        version TEXT NOT NULL,
        components TEXT NOT NULL,
        PRIMARY KEY (image_id)
    )""",
    f"""CREATE TABLE ratings (
        {_IMAGE_FK},
        value INTEGER NOT NULL CHECK (value IN (1, 2, 3)),
        rated_at TEXT NOT NULL,
        PRIMARY KEY (image_id)
    )""",
    """CREATE TABLE collections (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL
    )""",
    f"""CREATE TABLE collection_items (
        collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
        {_IMAGE_FK},
        added_at TEXT NOT NULL,
        PRIMARY KEY (collection_id, image_id)
    )""",
    f"""CREATE TABLE image_flags (
        {_IMAGE_FK},
        favorite INTEGER NOT NULL DEFAULT 0,
        hidden INTEGER NOT NULL DEFAULT 0,
        drawn INTEGER NOT NULL DEFAULT 0,
        note TEXT,
        PRIMARY KEY (image_id)
    )""",
    f"""CREATE TABLE embeddings (
        {_IMAGE_FK},
        model TEXT NOT NULL,
        vector BLOB NOT NULL,
        PRIMARY KEY (image_id, model)
    )""",
]


def _migrate_v1(conn: sqlite3.Connection) -> None:
    for statement in _SCHEMA_V1:
        conn.execute(statement)


def _migrate_v2(conn: sqlite3.Connection) -> None:
    """Три отдельные оценки сложности и метка вида картинки."""
    for axis in ("lines", "tone", "subject"):
        conn.execute(f"ALTER TABLE difficulty ADD COLUMN {axis} REAL NOT NULL DEFAULT 0")
    conn.execute(
        """ALTER TABLE difficulty ADD COLUMN kind TEXT NOT NULL DEFAULT 'drawing'
           CHECK (kind IN ('drawing', 'photo', 'pixel_art'))"""
    )


def _migrate_v3(conn: sqlite3.Connection) -> None:
    """Облака тегов; tags — JSON-список имён в порядке ввода."""
    conn.execute(
        """CREATE TABLE tag_clouds (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            tags TEXT NOT NULL,
            created_at TEXT NOT NULL
        )"""
    )


def _migrate_v4(conn: sqlite3.Connection) -> None:
    """Звёзды 1–5 вместо избранного (избранное становится 5★) и умные коллекции."""
    conn.execute(
        """ALTER TABLE image_flags ADD COLUMN stars INTEGER NOT NULL DEFAULT 0
           CHECK (stars BETWEEN 0 AND 5)"""
    )
    conn.execute("UPDATE image_flags SET stars = 5 WHERE favorite = 1")
    conn.execute("ALTER TABLE image_flags DROP COLUMN favorite")
    # params — JSON с параметрами фильтров, как в адресе страницы.
    conn.execute(
        """CREATE TABLE smart_collections (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            params TEXT NOT NULL,
            created_at TEXT NOT NULL
        )"""
    )


# Старые миграции не меняются: новое изменение схемы — новая функция в конце списка.
MIGRATIONS: list[Callable[[sqlite3.Connection], None]] = [
    _migrate_v1,
    _migrate_v2,
    _migrate_v3,
    _migrate_v4,
]
# Миграции, переписывающие данные пользователя: перед ними база копируется.
_BACKUP_BEFORE = (4,)


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def connect(path: Path, shared: bool = False) -> sqlite3.Connection:
    """Открывает базу (autocommit), включает WAL и внешние ключи, мигрирует схему.

    shared — соединение передаётся между потоками; очерёдность обеспечивает вызывающий.
    """
    conn = sqlite3.connect(path, isolation_level=None, timeout=30, check_same_thread=not shared)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    _backup_before_migration(conn, path)
    migrate(conn)
    return conn


def _backup_before_migration(conn: sqlite3.Connection, path: Path) -> None:
    """Копия в backups/pre_v<номер>.sqlite. Ротация копий её не удаляет.

    У новой базы копировать нечего. Готовая копия не перезаписывается.
    """
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    for number in _BACKUP_BEFORE:
        if not 0 < version < number <= len(MIGRATIONS):
            continue
        target = Path(path).parent / "backups" / f"pre_v{number}.sqlite"
        if target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(".tmp")
        writer = sqlite3.connect(temporary)
        try:
            conn.backup(writer)
            writer.execute("PRAGMA journal_mode=DELETE")  # копия — один файл без -wal
        finally:
            writer.close()
        os.replace(temporary, target)


def migrate(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > len(MIGRATIONS):
        raise RuntimeError(f"База создана более новой версией приложения (схема {version})")
    for number, migration in enumerate(MIGRATIONS[version:], start=version + 1):
        with transaction(conn):
            migration(conn)
            conn.execute(f"PRAGMA user_version = {number}")


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """Транзакция: COMMIT при успехе, ROLLBACK при любом исключении."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
