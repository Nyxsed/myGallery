"""Проверки базы и data_dir. Без fix ничего не меняется.

fix делает только безопасное: ставит картинки без превью в очередь thumbs, удаляет превью
без картинки и брошенные временные файлы превью, чистит вычисленные строки без картинки.
Ручные данные и записи о картинках не удаляются.
"""

import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

from gallery import stages
from gallery.config import Config
from gallery.db import DERIVED_TABLES, transaction
from gallery.thumbs import thumb_path

_THUMB = re.compile(r"([0-9a-f]{64})\.webp")
_TEMPORARY = re.compile(r"[0-9a-f]{64}\.\d+\.tmp")
_STALE_SECONDS = 3600  # свежий временный файл может писаться прямо сейчас


@dataclass
class Report:
    integrity: list[str] = field(default_factory=list)  # пусто — всё в порядке
    missing_thumbs: list[int] = field(default_factory=list)  # этап пройден, а превью нет
    orphan_thumbs: list[Path] = field(default_factory=list)  # превью без картинки
    temporary: list[Path] = field(default_factory=list)
    orphan_rows: dict[str, int] = field(default_factory=dict)  # таблица → строк без родителя
    without_paths: int = 0  # картинки без единого пути (их убирает purge)
    broken: list[tuple[str, str]] = field(default_factory=list)  # (путь, ошибка)
    stage_errors: list[tuple[str, str, str]] = field(default_factory=list)  # (этап, путь, ошибка)
    database_bytes: int = 0
    thumbs_bytes: int = 0
    thumbs_count: int = 0
    backups_bytes: int = 0


@dataclass
class Fixed:
    queued_thumbs: int = 0
    removed_files: int = 0
    removed_rows: int = 0


def diagnose(conn: sqlite3.Connection, config: Config) -> Report:
    report = Report()
    report.integrity = [row[0] for row in conn.execute("PRAGMA integrity_check") if row[0] != "ok"]
    for row in conn.execute("PRAGMA foreign_key_check"):
        report.orphan_rows[row[0]] = report.orphan_rows.get(row[0], 0) + 1
    report.without_paths = conn.execute(
        "SELECT COUNT(*) FROM images i WHERE NOT EXISTS "
        "(SELECT 1 FROM files f WHERE f.image_id = i.id)"
    ).fetchone()[0]
    report.missing_thumbs = _missing_thumbs(conn, config)
    _scan_thumbs(conn, config, report)
    _collect_errors(conn, report)
    report.database_bytes = sum(
        _size(Path(f"{config.db_path}{suffix}")) for suffix in ("", "-wal", "-shm")
    )
    if config.backups_dir.is_dir():
        report.backups_bytes = sum(_size(p) for p in config.backups_dir.iterdir())
    return report


def _missing_thumbs(conn: sqlite3.Connection, config: Config) -> list[int]:
    rows = conn.execute(
        f"""SELECT i.id, i.sha256 FROM images i JOIN stage_runs s ON s.image_id = i.id
            WHERE s.stage = 'thumbs' AND s.version = ? AND s.error IS NULL AND {stages.ACTIVE}
            ORDER BY i.id""",
        (stages.STAGES["thumbs"],),
    )
    return [r["id"] for r in rows if not thumb_path(config.thumbs_dir, r["sha256"]).is_file()]


def _scan_thumbs(conn: sqlite3.Connection, config: Config, report: Report) -> None:
    """Неизвестные имена в папке превью не трогаются и в отчёт не попадают."""
    if not config.thumbs_dir.is_dir():
        return
    known = {row[0] for row in conn.execute("SELECT sha256 FROM images")}
    old = time.time() - _STALE_SECONDS
    for folder in sorted(p for p in config.thumbs_dir.iterdir() if p.is_dir()):
        with os.scandir(folder) as entries:
            for entry in entries:
                size = entry.stat().st_size
                report.thumbs_bytes += size
                match = _THUMB.fullmatch(entry.name)
                if match:
                    report.thumbs_count += 1
                    if match[1] not in known:
                        report.orphan_thumbs.append(Path(entry.path))
                elif _TEMPORARY.fullmatch(entry.name) and entry.stat().st_mtime < old:
                    report.temporary.append(Path(entry.path))


def _collect_errors(conn: sqlite3.Connection, report: Report) -> None:
    path = """(SELECT f.root || '/' || f.rel_path FROM files f
               WHERE f.image_id = i.id ORDER BY f.missing_since IS NOT NULL, f.id LIMIT 1)"""
    rows = conn.execute(
        f"""SELECT COALESCE({path}, i.sha256), COALESCE(i.error, '') FROM images i
            WHERE i.status = 'error' ORDER BY 1"""
    )
    report.broken = [(row[0], row[1]) for row in rows]
    rows = conn.execute(
        f"""SELECT s.stage, COALESCE({path}, i.sha256), s.error FROM stage_runs s
            JOIN images i ON i.id = s.image_id WHERE s.error IS NOT NULL ORDER BY 1, 2"""
    )
    report.stage_errors = [(row[0], row[1], row[2]) for row in rows]


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def apply_fix(conn: sqlite3.Connection, report: Report) -> Fixed:
    """Вызывающий держит блокировку update: превью в это время никто не создаёт."""
    fixed = Fixed(queued_thumbs=len(report.missing_thumbs))
    with transaction(conn):
        conn.executemany(
            "DELETE FROM stage_runs WHERE image_id = ? AND stage = 'thumbs'",
            [(image_id,) for image_id in report.missing_thumbs],
        )
        for table in (t for t in DERIVED_TABLES if t in report.orphan_rows):
            fixed.removed_rows += conn.execute(
                f"DELETE FROM {table} WHERE image_id NOT IN (SELECT id FROM images)"
            ).rowcount
    for path in (*report.orphan_thumbs, *report.temporary):
        # Пока шла проверка, картинка могла появиться в базе.
        match = _THUMB.fullmatch(path.name)
        if match and conn.execute("SELECT 1 FROM images WHERE sha256 = ?", (match[1],)).fetchone():
            continue
        path.unlink(missing_ok=True)
        fixed.removed_files += 1
    return fixed


def vacuum(conn: sqlite3.Connection, config: Config) -> tuple[int, int]:
    """Сжимает базу; возвращает размер до и после в байтах."""
    before = _size(config.db_path) + _size(Path(f"{config.db_path}-wal"))
    # Временная копия — в памяти: по умолчанию SQLite пишет её в %TEMP% на диске C:.
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("VACUUM")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return before, _size(config.db_path) + _size(Path(f"{config.db_path}-wal"))
