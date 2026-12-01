"""Инкрементальное сканирование (docs/ARCHITECTURE.md).

Хеширование и чтение заголовков идут в потоках, запись в базу — только в главном.
"""

import hashlib
import json
import logging
import os
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass

from tqdm import tqdm

from gallery.config import Config, ConfigError, is_inside, normalize_path, require_roots
from gallery.db import transaction, utcnow
from gallery.images import ImageInfo, describe_error, probe
from gallery.walk import FoundFile, compile_globs, join_path, path_key, walk

log = logging.getLogger(__name__)

BATCH_SIZE = 200


@dataclass
class ScanSummary:
    new: int = 0
    moved: int = 0
    copied: int = 0
    modified: int = 0
    unchanged: int = 0
    missing: int = 0
    restored: int = 0
    errors: int = 0


@dataclass(frozen=True)
class Scope:
    root: str
    subdir: str  # "" — весь корень


@dataclass(frozen=True)
class Hashed:
    found: FoundFile
    sha256: str | None = None
    info: ImageInfo | None = None
    error: str | None = None


def scan(
    conn: sqlite3.Connection,
    config: Config,
    root: str | None = None,
    limit: int | None = None,
    dry_run: bool = False,
    progress: bool = False,
) -> ScanSummary:
    """При limit пропавшие файлы не помечаются: область просмотрена не полностью."""
    if dry_run:
        with preview(conn, config, root, limit, progress) as summary:
            return summary
    scopes = _resolve_scopes(config, root)
    return _Scanner(conn, config, progress, dry_run=False).run(scopes, limit, root is None)


@contextmanager
def preview(
    conn: sqlite3.Connection,
    config: Config,
    root: str | None = None,
    limit: int | None = None,
    progress: bool = False,
) -> Iterator[ScanSummary]:
    """Пробный скан: внутри блока база выглядит как после скана, на выходе всё откатывается."""
    scopes = _resolve_scopes(config, root)
    scanner = _Scanner(conn, config, progress, dry_run=True)
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield scanner.run(scopes, limit, root is None)
    finally:
        conn.execute("ROLLBACK")


def _resolve_scopes(config: Config, root: str | None) -> list[Scope]:
    if root is None:
        require_roots(config.roots)
        return [Scope(r, "") for r in config.roots]
    target = normalize_path(root)
    for configured in config.roots:
        if is_inside(target, configured):
            require_roots((configured,))
            subdir = target[len(configured) :].strip("/")
            if not os.path.isdir(target):
                raise ConfigError(f"--root: папка не найдена: {target}")
            return [Scope(configured, subdir)]
    raise ConfigError(f"--root: {target} не лежит внутри roots из конфига")


def hash_file(path: str) -> str:
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _hash_and_probe(found: FoundFile) -> Hashed:
    try:
        digest = hash_file(found.abs_path)
        info = probe(found.abs_path)
        stat = os.stat(found.abs_path)
    except OSError as error:
        return Hashed(found, error=describe_error(error))
    if (stat.st_size, stat.st_mtime_ns) != (found.size, found.mtime_ns):
        return Hashed(found, error="файл изменился во время сканирования")
    return Hashed(found, digest, info)


class _Scanner:
    def __init__(
        self, conn: sqlite3.Connection, config: Config, progress: bool, dry_run: bool
    ) -> None:
        self.conn = conn
        self.config = config
        self.progress = progress
        self.dry_run = dry_run
        self.summary = ScanSummary()
        self.scan_id = 0

    def run(self, scopes: list[Scope], limit: int | None, everything: bool) -> ScanSummary:
        label = ", ".join(join_path(s.root, s.subdir) for s in scopes)
        if limit is not None:
            label += f" (limit {limit})"
        self.scan_id = self.conn.execute(
            "INSERT INTO scans (started_at, scope) VALUES (?, ?)", (utcnow(), label)
        ).lastrowid
        excludes = compile_globs(self.config.exclude_globs)
        left = limit
        for scope in scopes:
            result = walk(scope.root, scope.subdir, self.config.extensions, excludes)
            files = result.files if left is None else result.files[:left]
            if left is not None:
                left -= len(files)
            for rel in result.unreadable:
                log.warning("Не удалось прочитать: %s", join_path(scope.root, rel))
                self.summary.errors += 1
            self._process(files)
            if limit is None:
                self._mark_missing(scope, result.unreadable)
        if everything and limit is None:
            self._mark_outside_roots()
        self._finish()
        return self.summary

    def _process(self, files: list[FoundFile]) -> None:
        to_hash = self._skip_unchanged(files)
        bar = tqdm(total=len(to_hash), desc="scan", unit="файл", disable=not self.progress)
        with ThreadPoolExecutor(max_workers=self.config.workers) as pool, bar:
            for batch in _batches(to_hash):
                results = list(pool.map(_hash_and_probe, batch))
                with self._write():
                    for item in results:
                        self._apply(item)
                bar.update(len(batch))

    def _skip_unchanged(self, files: list[FoundFile]) -> list[FoundFile]:
        """Тот же путь, size и mtime — хеш не считаем, только отмечаем, что файл виден."""
        changed = []
        for batch in _batches(files):
            with self._write():
                for found in batch:
                    row = self._row_for(found)
                    stat = (found.size, found.mtime_ns)
                    if row is None or (row["size"], row["mtime_ns"]) != stat:
                        changed.append(found)
                        continue
                    if row["missing_since"] is None:
                        self.summary.unchanged += 1
                    else:
                        self.summary.restored += 1
                    self._update_file(row["id"], found, row["image_id"])
        return changed

    def _apply(self, item: Hashed) -> None:
        found = item.found
        row = self._row_for(found)
        if item.sha256 is None:
            log.error("%s: %s", found.abs_path, item.error)
            self.summary.errors += 1
            if row is not None:  # файл на месте, пропавшим его не считаем
                self.conn.execute(
                    "UPDATE files SET last_seen_scan = ?, missing_since = NULL WHERE id = ?",
                    (self.scan_id, row["id"]),
                )
            return
        image_id, is_new_image = self._image_for(item)
        if row is not None:
            if row["image_id"] != image_id:
                self.summary.modified += 1
            elif row["missing_since"] is not None:
                self.summary.restored += 1
            else:
                self.summary.unchanged += 1
            self._update_file(row["id"], found, image_id)
            return
        old = None if is_new_image else self._vanished_row(image_id)
        if old is not None:
            self.summary.moved += 1
            self._update_file(old["id"], found, image_id)
            return
        if is_new_image:
            self.summary.new += 1
        else:
            self.summary.copied += 1
        self._insert_file(found, image_id)

    def _image_for(self, item: Hashed) -> tuple[int, bool]:
        row = self.conn.execute("SELECT id FROM images WHERE sha256 = ?", (item.sha256,)).fetchone()
        if row is not None:
            return row["id"], False
        info = item.info or ImageInfo(error="нет данных")
        if info.error:
            log.error("%s: %s", item.found.abs_path, info.error)
            self.summary.errors += 1
        cursor = self.conn.execute(
            """INSERT INTO images
               (sha256, width, height, format, is_animated, first_seen, status, error)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                item.sha256,
                info.width,
                info.height,
                info.format,
                int(info.is_animated),
                utcnow(),
                "error" if info.error else "ok",
                info.error,
            ),
        )
        return cursor.lastrowid, True

    def _vanished_row(self, image_id: int) -> sqlite3.Row | None:
        """Прежний путь той же картинки, по которому файла больше нет (значит, это перенос)."""
        rows = self.conn.execute(
            "SELECT id, root, rel_path FROM files WHERE image_id = ? ORDER BY id", (image_id,)
        ).fetchall()
        for row in rows:
            # Недоступный корень из конфига — не доказательство, что файла нет.
            # Корня, убранного из конфига (папку переименовали), может уже не быть.
            reachable = os.path.isdir(row["root"]) or not self._configured(row["root"])
            if reachable and not os.path.isfile(join_path(row["root"], row["rel_path"])):
                return row
        return None

    def _row_for(self, found: FoundFile) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM files WHERE path_key = ?", (path_key(found.root, found.rel_path),)
        ).fetchone()

    def _update_file(self, file_id: int, found: FoundFile, image_id: int) -> None:
        self.conn.execute(
            """UPDATE files SET image_id = ?, root = ?, rel_path = ?, path_key = ?, size = ?,
               mtime_ns = ?, last_seen_scan = ?, missing_since = NULL WHERE id = ?""",
            (image_id, *self._file_values(found), file_id),
        )

    def _insert_file(self, found: FoundFile, image_id: int) -> None:
        self.conn.execute(
            """INSERT INTO files
               (image_id, root, rel_path, path_key, size, mtime_ns, last_seen_scan)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (image_id, *self._file_values(found)),
        )

    def _file_values(self, found: FoundFile) -> tuple[str, str, str, int, int, int]:
        key = path_key(found.root, found.rel_path)
        return found.root, found.rel_path, key, found.size, found.mtime_ns, self.scan_id

    def _mark_missing(self, scope: Scope, unreadable: list[str]) -> None:
        prefix = path_key(scope.root, scope.subdir + "/" if scope.subdir else "")
        blocked = [path_key(scope.root, rel) for rel in unreadable]
        rows = self.conn.execute(
            """SELECT id, path_key FROM files
               WHERE missing_since IS NULL AND last_seen_scan IS NOT ?""",
            (self.scan_id,),
        ).fetchall()
        gone = [
            row["id"]
            for row in rows
            if row["path_key"].startswith(prefix)
            and not any(is_inside(row["path_key"], b) for b in blocked)
        ]
        now = utcnow()
        with self._write():
            self.conn.executemany(
                "UPDATE files SET missing_since = ? WHERE id = ?", [(now, i) for i in gone]
            )
        self.summary.missing += len(gone)

    def _configured(self, path: str) -> bool:
        return any(is_inside(path, root) for root in self.config.roots)

    def _mark_outside_roots(self) -> None:
        """Пути вне нынешних roots: папку убрали из конфига или переименовали.

        Пометка мягкая: если вернуть папку в roots, следующий скан снимет её.
        """
        rows = self.conn.execute(
            "SELECT id, path_key FROM files WHERE missing_since IS NULL"
        ).fetchall()
        gone = [row["id"] for row in rows if not self._configured(row["path_key"])]
        now = utcnow()
        with self._write():
            self.conn.executemany(
                "UPDATE files SET missing_since = ? WHERE id = ?", [(now, i) for i in gone]
            )
        self.summary.missing += len(gone)

    def _finish(self) -> None:
        with self._write():
            # Картинки без единого пути (содержимое файла заменили): запоминаем, с каких пор.
            self.conn.execute(
                """UPDATE images SET orphaned_since = ? WHERE orphaned_since IS NULL
                   AND NOT EXISTS (SELECT 1 FROM files f WHERE f.image_id = images.id)""",
                (utcnow(),),
            )
            self.conn.execute(
                """UPDATE images SET orphaned_since = NULL WHERE orphaned_since IS NOT NULL
                   AND EXISTS (SELECT 1 FROM files f WHERE f.image_id = images.id)"""
            )
            self.conn.execute(
                "UPDATE scans SET finished_at = ?, counters = ? WHERE id = ?",
                (utcnow(), json.dumps(asdict(self.summary)), self.scan_id),
            )

    @contextmanager
    def _write(self) -> Iterator[None]:
        if self.dry_run:  # внешняя транзакция уже открыта и будет откатана
            yield
        else:
            with transaction(self.conn):
                yield


def _batches(items: list[FoundFile]) -> Iterator[list[FoundFile]]:
    for start in range(0, len(items), BATCH_SIZE):
        yield items[start : start + BATCH_SIZE]
