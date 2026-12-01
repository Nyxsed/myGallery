"""Копии базы в data_dir/backups через backup API SQLite: безопасно при работающем сервере."""

import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from gallery.config import Config

KEEP = 10
# Ротация удаляет только файлы с такими именами: свои копии под другим именем не трогаются.
_NAME = re.compile(r"gallery_\d{8}_\d{6}_\d{6}\.sqlite")


@dataclass(frozen=True)
class BackupResult:
    path: Path
    size: int
    removed: tuple[str, ...]


def backup_database(config: Config, keep: int = KEEP) -> BackupResult:
    directory = config.backups_dir
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"gallery_{datetime.now():%Y%m%d_%H%M%S_%f}.sqlite"
    temporary = target.with_suffix(".tmp")
    try:
        _copy(config.db_path, temporary)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return BackupResult(target, target.stat().st_size, _rotate(directory, keep))


def _copy(source: Path, target: Path) -> None:
    reader = sqlite3.connect(source, timeout=30)
    try:
        writer = sqlite3.connect(target)
        try:
            reader.backup(writer)
            writer.execute("PRAGMA journal_mode=DELETE")  # копия — один файл без -wal
        finally:
            writer.close()
    finally:
        reader.close()


def _rotate(directory: Path, keep: int) -> tuple[str, ...]:
    found = sorted(p for p in directory.iterdir() if _NAME.fullmatch(p.name))
    old = found[:-keep]
    for path in old:
        path.unlink(missing_ok=True)
    return tuple(p.name for p in old)
