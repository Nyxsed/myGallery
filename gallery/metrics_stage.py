"""Этап metrics: расчёт в пуле процессов, запись в базу и сводка распределений."""

import logging
import os
import sqlite3
from dataclasses import dataclass
from itertools import islice

import cv2
import numpy as np
from tqdm import tqdm

from gallery import stages
from gallery.config import Config, require_roots
from gallery.db import transaction
from gallery.images import describe_error, load_rgb
from gallery.metrics import LONG_SIDE, compute_all, normalize
from gallery.pool import run_pool

log = logging.getLogger(__name__)

STAGE = "metrics"
BATCH_SIZE = 50


@dataclass(frozen=True)
class Task:
    image_id: int
    paths: tuple[str, ...]
    width: int | None
    height: int | None


@dataclass(frozen=True)
class Result:
    image_id: int
    path: str
    values: dict[str, float] | None = None
    error: str | None = None
    vanished: bool = False  # файла нет на диске: это не ошибка картинки


@dataclass
class MetricsSummary:
    computed: int = 0
    skipped: int = 0  # уже посчитаны текущей версией
    errors: int = 0


@dataclass(frozen=True)
class Distribution:
    name: str
    count: int
    minimum: float
    p10: float
    median: float
    p90: float
    maximum: float
    mean: float


def measure(task: Task) -> Result:
    """Работает в дочернем процессе: в базу не пишет, ошибки возвращает в Result."""
    path = next((p for p in task.paths if os.path.isfile(p)), None)
    if path is None:
        message = "файл не найден, запусти scan"
        return Result(task.image_id, task.paths[0], error=message, vanished=True)
    cv2.setNumThreads(1)  # параллельность уже даёт пул процессов
    try:
        # Двойной запас, чтобы уменьшенное декодирование JPEG не влияло на метрики.
        image = load_rgb(path, draft_size=LONG_SIDE * 2)
        width, height = task.width, task.height
        if not width or not height:
            width, height = image.size
        values = compute_all(normalize(image), width, height)
    except Exception as error:  # ошибка на файле не должна ронять прогон
        return Result(task.image_id, path, error=describe_error(error))
    return Result(task.image_id, path, values)


def run_metrics(
    conn: sqlite3.Connection,
    config: Config,
    limit: int | None = None,
    force: bool = False,
    retry_errors: bool = False,
    progress: bool = False,
) -> MetricsSummary:
    require_roots(config.roots)
    if force:  # снимаем отметки: прерванный пересчёт продолжится обычным запуском
        stages.reset(conn, STAGE, list(islice(stages.active(conn), limit)))
    elif retry_errors:
        stages.reset_errors(conn, STAGE)
    waiting = list(stages.pending(conn, STAGE))
    summary = MetricsSummary(skipped=_count_done(conn))
    tasks = [_task_for(conn, image_id) for image_id in waiting[:limit]]
    if not tasks:
        return summary
    results = run_pool(measure, tasks, config.workers)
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


def describe(conn: sqlite3.Connection) -> list[Distribution]:
    """Распределение каждой метрики по картинкам, посчитанным текущей версией."""
    result = []
    for name, values in _values_by_name(conn).items():
        data = np.array(values)
        points = np.percentile(data, (0, 10, 50, 90, 100))
        result.append(Distribution(name, len(data), *map(float, points), float(data.mean())))
    return result


def current_metrics(conn: sqlite3.Connection) -> sqlite3.Cursor:
    """Строки (name, image_id, value, sha256) текущей версии этапа у доступных картинок."""
    return conn.execute(
        f"""SELECT m.name, m.image_id, m.value, i.sha256
            FROM metrics m
            JOIN images i ON i.id = m.image_id
            JOIN stage_runs s ON s.image_id = m.image_id
            WHERE s.stage = ? AND s.version = ? AND s.error IS NULL AND {stages.ACTIVE}
            ORDER BY m.name, m.value, m.image_id""",
        (STAGE, stages.STAGES[STAGE]),
    )


def _values_by_name(conn: sqlite3.Connection) -> dict[str, list[float]]:
    grouped: dict[str, list[float]] = {}
    for row in current_metrics(conn):
        grouped.setdefault(row["name"], []).append(row["value"])
    return grouped


def _count_done(conn: sqlite3.Connection) -> int:
    return next(s.done for s in stages.status(conn) if s.name == STAGE)


def _task_for(conn: sqlite3.Connection, image_id: int) -> Task:
    row = conn.execute("SELECT width, height FROM images WHERE id = ?", (image_id,)).fetchone()
    return Task(image_id, stages.live_paths(conn, image_id), row["width"], row["height"])


def _store(conn: sqlite3.Connection, batch: list[Result], summary: MetricsSummary) -> None:
    with transaction(conn):
        for result in batch:
            if result.values is None:
                log.error("%s: %s", result.path, result.error)
                if not result.vanished:  # иначе картинка остаётся в очереди
                    stages.mark_error(conn, result.image_id, STAGE, result.error or "")
                summary.errors += 1
                continue
            _replace_values(conn, result.image_id, result.values)
            stages.mark_done(conn, result.image_id, STAGE)
            summary.computed += 1


def _replace_values(conn: sqlite3.Connection, image_id: int, values: dict[str, float]) -> None:
    """Старый набор заменяется целиком: убранные из алгоритма метрики не остаются."""
    conn.execute("DELETE FROM metrics WHERE image_id = ?", (image_id,))
    conn.executemany(
        "INSERT INTO metrics (image_id, name, value) VALUES (?, ?, ?)",
        [(image_id, name, value) for name, value in values.items()],
    )
