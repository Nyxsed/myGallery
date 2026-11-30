"""Этап tag: чтение картинок в потоках, инференс и запись в базу в главном потоке."""

import logging
import os
import sqlite3
import time
from collections import deque
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import islice
from typing import Protocol

import numpy as np
from tqdm import tqdm

from gallery import stages
from gallery.config import Config, require_roots
from gallery.db import transaction
from gallery.images import describe_error, load_rgb
from gallery.tagger import Label, OnnxTagger, is_out_of_memory, preprocess

log = logging.getLogger(__name__)

STAGE = "tag"


class Tagger(Protocol):
    labels: list[Label]
    size: int
    provider: str

    def predict(self, batch: np.ndarray) -> np.ndarray: ...


@dataclass(frozen=True)
class Task:
    image_id: int
    paths: tuple[str, ...]


@dataclass(frozen=True)
class Loaded:
    image_id: int
    path: str
    pixels: np.ndarray | None = None
    error: str | None = None
    vanished: bool = False  # файла нет на диске: это не ошибка картинки


@dataclass
class TagSummary:
    tagged: int = 0
    skipped: int = 0  # уже обработаны этой моделью
    errors: int = 0
    batch_size: int = 0  # итоговый, мог уменьшиться из-за нехватки памяти
    provider: str = ""
    seconds: float = 0.0  # только обработка, без загрузки модели


def load(task: Task, size: int) -> Loaded:
    """Работает в потоке: в базу не пишет, ошибки возвращает в Loaded."""
    path = next((p for p in task.paths if os.path.isfile(p)), None)
    if path is None:
        message = "файл не найден, запусти scan"
        return Loaded(task.image_id, task.paths[0], error=message, vanished=True)
    try:
        pixels = preprocess(load_rgb(path, draft_size=size * 2), size)
    except Exception as error:  # ошибка на файле не должна ронять прогон
        return Loaded(task.image_id, path, error=describe_error(error))
    return Loaded(task.image_id, path, pixels)


def prefetch(tasks: Iterable[Task], size: int, workers: int, depth: int) -> Iterator[Loaded]:
    """Результаты в порядке задач; одновременно в памяти не больше depth картинок."""
    iterator = iter(tasks)
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        queue = deque(pool.submit(load, task, size) for task in islice(iterator, depth))
        while queue:
            future = queue.popleft()
            queue.extend(pool.submit(load, task, size) for task in islice(iterator, 1))
            yield future.result()
    finally:
        pool.shutdown(cancel_futures=True)


class BatchRunner:
    """Инференс с уменьшением батча при нехватке памяти."""

    def __init__(self, tagger: Tagger, batch_size: int) -> None:
        self.tagger = tagger
        self.batch_size = batch_size

    def run(self, pixels: list[np.ndarray]) -> np.ndarray:
        results: list[np.ndarray] = []
        start = 0
        while start < len(pixels):
            chunk = pixels[start : start + self.batch_size]
            try:
                results.append(self.tagger.predict(np.stack(chunk)))
            except Exception as error:
                # При батче 1 уменьшать нечего; прочие ошибки — не вина картинок.
                if not is_out_of_memory(error) or len(chunk) == 1:
                    raise
                self.batch_size = max(1, len(chunk) // 2)
                log.warning("Не хватило памяти, батч уменьшен до %d", self.batch_size)
                continue
            start += len(chunk)
        return np.concatenate(results)


def run_tag(
    conn: sqlite3.Connection,
    config: Config,
    model: str | None = None,
    limit: int | None = None,
    force: bool = False,
    retry_errors: bool = False,
    progress: bool = False,
    tagger: Tagger | None = None,
) -> TagSummary:
    require_roots(config.roots)
    model = model or config.tagger.model
    version = stages.version_of(STAGE, model)
    if force:  # снимаем отметки: прерванный пересчёт продолжится обычным запуском
        stages.reset(conn, STAGE, list(islice(stages.active(conn), limit)), version)
    elif retry_errors:
        stages.reset_errors(conn, STAGE, version)
    ids = list(islice(stages.pending(conn, STAGE, version), limit))
    summary = TagSummary(skipped=stages.done_count(conn, STAGE, version))
    if not ids:
        return summary  # модель не загружаем
    if tagger is None:
        tagger = OnnxTagger(config.models_dir, model, config.tagger.providers)
    summary.provider = tagger.provider
    if progress:
        print(f"Модель: {model}; провайдер: {tagger.provider}", flush=True)
    log.info("tag: модель %s, провайдер %s", model, tagger.provider)
    tasks = [Task(image_id, stages.live_paths(conn, image_id)) for image_id in ids]
    runner = BatchRunner(tagger, config.tagger.batch_size)
    started = time.perf_counter()
    _process(conn, config, model, runner, tasks, summary, progress)
    summary.seconds = round(time.perf_counter() - started, 1)
    summary.batch_size = runner.batch_size
    return summary


def _process(
    conn: sqlite3.Connection,
    config: Config,
    model: str,
    runner: BatchRunner,
    tasks: list[Task],
    summary: TagSummary,
    progress: bool,
) -> None:
    size = config.tagger.batch_size
    loaded = prefetch(tasks, runner.tagger.size, config.workers, max(size * 4, config.workers))
    writer = _Writer(conn, config.tagger.store_min_score, model, runner.tagger.labels)
    with tqdm(total=len(tasks), desc=STAGE, unit="шт", disable=not progress) as bar:
        # Каждый батч пишется своей транзакцией: прерывание не теряет готовое.
        while batch := list(islice(loaded, size)):
            ready = [item for item in batch if item.pixels is not None]
            scores = runner.run([item.pixels for item in ready]) if ready else []
            writer.store(batch, ready, scores, summary)
            bar.update(len(batch))


class _Writer:
    def __init__(
        self, conn: sqlite3.Connection, min_score: float, model: str, labels: list[Label]
    ) -> None:
        self.conn = conn
        self.min_score = min_score
        self.model = model
        self.version = stages.version_of(STAGE, model)
        self.labels = labels
        self.tag_ids: dict[int, int] = {}  # номер выхода модели -> tags.id

    def store(
        self,
        batch: list[Loaded],
        ready: list[Loaded],
        scores: Iterable[np.ndarray],
        summary: TagSummary,
    ) -> None:
        with transaction(self.conn):
            for item in batch:
                if item.pixels is None:
                    log.error("%s: %s", item.path, item.error)
                    if not item.vanished:  # иначе картинка остаётся в очереди
                        error = item.error or ""
                        stages.mark_error(self.conn, item.image_id, STAGE, error, self.version)
                    summary.errors += 1
            for item, row in zip(ready, scores, strict=True):
                self._replace_tags(item.image_id, row)
                stages.mark_done(self.conn, item.image_id, STAGE, self.version)
                summary.tagged += 1

    def _replace_tags(self, image_id: int, scores: np.ndarray) -> None:
        self.conn.execute(
            "DELETE FROM auto_tags WHERE image_id = ? AND model = ?", (image_id, self.model)
        )
        self.conn.executemany(
            "INSERT OR REPLACE INTO auto_tags (image_id, tag_id, model, score) VALUES (?, ?, ?, ?)",
            [
                (image_id, self._tag_id(int(index)), self.model, float(scores[index]))
                for index in np.flatnonzero(scores >= self.min_score)
            ],
        )

    def _tag_id(self, index: int) -> int:
        if index not in self.tag_ids:
            label = self.labels[index]
            key = (label.name, label.category)
            self.conn.execute("INSERT OR IGNORE INTO tags (name, category) VALUES (?, ?)", key)
            self.tag_ids[index] = self.conn.execute(
                "SELECT id FROM tags WHERE name = ? AND category = ?", key
            ).fetchone()[0]
        return self.tag_ids[index]


@dataclass(frozen=True)
class DropPlan:
    model: str
    tags: int  # строк auto_tags
    images: int
    runs: int  # отметок этапа


def plan_drop_model(conn: sqlite3.Connection, model: str) -> DropPlan:
    tags, images = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT image_id) FROM auto_tags WHERE model = ?", (model,)
    ).fetchone()
    runs = conn.execute(
        f"SELECT COUNT(*) FROM stage_runs WHERE {_RUNS_OF_MODEL}", _run_params(model)
    ).fetchone()[0]
    return DropPlan(model, tags, images, runs)


def drop_model(conn: sqlite3.Connection, model: str) -> None:
    """Удаляет автотеги модели и отметки этапа. Ручные данные не трогаются."""
    with transaction(conn):
        conn.execute("DELETE FROM auto_tags WHERE model = ?", (model,))
        conn.execute(f"DELETE FROM stage_runs WHERE {_RUNS_OF_MODEL}", _run_params(model))


# Версия этапа имеет вид «<алгоритм>:<модель>».
_RUNS_OF_MODEL = "stage = ? AND substr(version, instr(version, ':') + 1) = ?"


def _run_params(model: str) -> tuple[str, str]:
    return STAGE, model
