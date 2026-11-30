"""Этап thumbs: превью WebP и pHash (картинка уже декодирована)."""

import logging
import os
import sqlite3
from collections.abc import Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

from PIL import Image
from tqdm import tqdm

from gallery import stages
from gallery.config import Config, require_roots
from gallery.db import transaction
from gallery.images import describe_error, load_rgb
from gallery.phash import phash
from gallery.walk import join_path

log = logging.getLogger(__name__)

STAGE = "thumbs"
BATCH_SIZE = 100


@dataclass(frozen=True)
class Task:
    image_id: int
    paths: tuple[str, ...]
    thumb_path: Path
    size: int
    quality: int


@dataclass(frozen=True)
class Result:
    image_id: int
    path: str
    phash: int | None = None
    created: bool = False
    error: str | None = None
    vanished: bool = False  # файла нет на диске: это не ошибка картинки


@dataclass
class ThumbsSummary:
    created: int = 0
    reused: int = 0
    errors: int = 0


def thumb_path(thumbs_dir: Path, sha256: str) -> Path:
    return thumbs_dir / sha256[:2] / f"{sha256}.webp"


def make_thumb(task: Task) -> Result:
    """Работает в дочернем процессе: в базу не пишет, ошибки возвращает в Result."""
    path = next((p for p in task.paths if os.path.isfile(p)), None)
    if path is None:
        message = "файл не найден, запусти scan"
        return Result(task.image_id, task.paths[0], error=message, vanished=True)
    try:
        # Двойной запас по размеру, чтобы уменьшенное декодирование JPEG не портило превью.
        image = load_rgb(path, draft_size=task.size * 2)
        value = phash(image)
        created = not task.thumb_path.is_file()
        if created:
            _save(image, task)
    except Exception as error:  # ошибка на файле не должна ронять прогон
        return Result(task.image_id, path, error=describe_error(error))
    return Result(task.image_id, path, value, created)


def _save(image: Image.Image, task: Task) -> None:
    """Запись через временный файл: прерывание не оставит обрезанное превью."""
    image.thumbnail((task.size, task.size), Image.Resampling.LANCZOS)
    task.thumb_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = task.thumb_path.with_suffix(f".{os.getpid()}.tmp")
    try:
        image.save(temporary, "WEBP", quality=task.quality)
        os.replace(temporary, task.thumb_path)
    finally:
        temporary.unlink(missing_ok=True)


def run_thumbs(
    conn: sqlite3.Connection,
    config: Config,
    limit: int | None = None,
    retry_errors: bool = False,
    progress: bool = False,
) -> ThumbsSummary:
    require_roots(config.roots)
    if retry_errors:
        stages.reset_errors(conn, STAGE)
    ids = list(islice(stages.pending(conn, STAGE), limit))
    summary = ThumbsSummary()
    if not ids:
        return summary
    tasks = [_task_for(conn, config, image_id) for image_id in ids]
    results = _execute(tasks, config.workers)
    bar = tqdm(results, total=len(tasks), desc=STAGE, unit="шт", disable=not progress)
    batch: list[Result] = []
    try:
        for result in bar:
            batch.append(result)
            if len(batch) >= BATCH_SIZE:
                _store(conn, batch, summary)
                batch = []
    finally:  # при прерывании сохраняем то, что уже посчитано
        _store(conn, batch, summary)
    return summary


def _task_for(conn: sqlite3.Connection, config: Config, image_id: int) -> Task:
    sha = conn.execute("SELECT sha256 FROM images WHERE id = ?", (image_id,)).fetchone()[0]
    rows = conn.execute(
        """SELECT root, rel_path FROM files
           WHERE image_id = ? AND missing_since IS NULL ORDER BY id""",
        (image_id,),
    )
    paths = tuple(join_path(row["root"], row["rel_path"]) for row in rows)
    return Task(
        image_id,
        paths,
        thumb_path(config.thumbs_dir, sha),
        config.thumb_size,
        config.thumb_quality,
    )


def _execute(tasks: Iterable[Task], workers: int) -> Iterator[Result]:
    """Пул процессов с ограниченной очередью: Ctrl+C не ждёт все 20 тысяч задач."""
    if workers == 1:
        yield from map(make_thumb, tasks)
        return
    iterator = iter(tasks)
    pool = ProcessPoolExecutor(max_workers=workers)
    try:
        running: set[Future[Result]] = {
            pool.submit(make_thumb, task) for task in islice(iterator, workers * 4)
        }
        while running:
            done, running = wait(running, return_when=FIRST_COMPLETED)
            running |= {pool.submit(make_thumb, task) for task in islice(iterator, len(done))}
            for future in done:
                yield future.result()
    finally:
        pool.shutdown(cancel_futures=True)


def _store(conn: sqlite3.Connection, batch: list[Result], summary: ThumbsSummary) -> None:
    with transaction(conn):
        for result in batch:
            if result.error:
                log.error("%s: %s", result.path, result.error)
                if not result.vanished:  # иначе картинка остаётся в очереди
                    stages.mark_error(conn, result.image_id, STAGE, result.error)
                summary.errors += 1
                continue
            conn.execute(
                "UPDATE images SET phash = ? WHERE id = ?", (result.phash, result.image_id)
            )
            stages.mark_done(conn, result.image_id, STAGE)
            if result.created:
                summary.created += 1
            else:
                summary.reused += 1
