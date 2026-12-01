"""gallery update: scan → thumbs → metrics → tag → difficulty.

Каждый этап берёт только ожидающие картинки. Ход работы пишется в data_dir/update_status.json:
по нему веб-интерфейс показывает прогресс обновления, запущенного откуда угодно.
"""

import json
import logging
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path

from gallery import stages
from gallery.backup import backup_database
from gallery.config import Config
from gallery.db import utcnow
from gallery.difficulty_stage import run_difficulty
from gallery.files import write_atomic
from gallery.images import describe_error
from gallery.lockfile import locked
from gallery.metrics_stage import run_metrics
from gallery.scan import preview, scan
from gallery.tag_stage import run_tag
from gallery.thumbs import run_thumbs

log = logging.getLogger(__name__)

STEPS = ("scan", "thumbs", "metrics", "tag", "difficulty")
QUEUED = ("thumbs", "metrics", "tag")  # этапы с очередью картинок


@dataclass
class StepResult:
    name: str
    counters: dict = field(default_factory=dict)
    seconds: float = 0.0
    error: str | None = None  # упал сам этап; ошибки отдельных файлов — в counters


@dataclass
class UpdatePlan:
    scan: dict | None = None  # что нашёл бы scan
    waiting: dict[str, int] = field(default_factory=dict)  # картинок на этап


def lock_path(config: Config) -> Path:
    return config.data_dir / "update.lock"


def status_path(config: Config) -> Path:
    return config.data_dir / "update_status.json"


def select_steps(only: Sequence[str] = (), skip: Sequence[str] = ()) -> list[str]:
    return [s for s in STEPS if (not only or s in only) and s not in skip]


def stage_version(config: Config, stage: str) -> str:
    return stages.version_of(stage, config.tagger.model if stage == "tag" else None)


def pending_count(conn: sqlite3.Connection, config: Config, stage: str) -> int:
    return sum(1 for _ in stages.pending(conn, stage, stage_version(config, stage)))


def plan_update(
    conn: sqlite3.Connection,
    config: Config,
    steps: list[str],
    limit: int | None = None,
    progress: bool = False,
) -> UpdatePlan:
    """Сколько обработает каждый этап. База не меняется, но новые файлы читаются целиком."""
    with locked(lock_path(config)):
        if "scan" not in steps:
            return UpdatePlan(waiting=_waiting(conn, config, steps, limit))
        with preview(conn, config, progress=progress) as summary:
            return UpdatePlan(asdict(summary), _waiting(conn, config, steps, limit))


def _waiting(
    conn: sqlite3.Connection, config: Config, steps: list[str], limit: int | None
) -> dict[str, int]:
    result = {}
    for stage in (s for s in steps if s in QUEUED):
        count = pending_count(conn, config, stage)
        result[stage] = count if limit is None else min(count, limit)
    return result


def run_update(
    conn: sqlite3.Connection,
    config: Config,
    steps: list[str],
    limit: int | None = None,
    progress: bool = False,
    announce: Callable[[StepResult], None] = lambda result: None,
    runners: dict[str, Callable] | None = None,
) -> list[StepResult]:
    """limit действует на thumbs, metrics и tag: scan и difficulty всегда полные."""
    runners = {**_runners(conn, config, limit, progress), **(runners or {})}
    with locked(lock_path(config)):
        status = _Status(conn, config, steps, limit)
        results: list[StepResult] = []
        try:
            backup_database(config)  # без копии базы не продолжаем
            for number, name in enumerate(steps):
                status.start(number, name)
                results.append(_run_step(name, runners[name]))
                status.add(results[-1])
                announce(results[-1])
                if name == "scan" and results[-1].error:
                    break  # без скана остальные этапы работали бы с устаревшими путями
        except BaseException as error:
            status.finish(describe_error(error))
            raise
        failed = [f"{r.name}: {r.error}" for r in results if r.error]
        status.finish("; ".join(failed) or None)
        return results


def _runners(
    conn: sqlite3.Connection, config: Config, limit: int | None, progress: bool
) -> dict[str, Callable]:
    return {
        "scan": lambda: scan(conn, config, progress=progress),
        "thumbs": lambda: run_thumbs(conn, config, limit, progress=progress),
        "metrics": lambda: run_metrics(conn, config, limit, progress=progress),
        "tag": lambda: run_tag(conn, config, limit=limit, progress=progress),
        "difficulty": lambda: run_difficulty(conn, config),
    }


def _run_step(name: str, runner: Callable) -> StepResult:
    started = time.perf_counter()
    result = StepResult(name)
    try:
        result.counters = asdict(runner())
    except Exception as error:  # упавший этап не отменяет остальные
        log.exception("update: этап %s", name)
        result.error = describe_error(error)
    result.seconds = round(time.perf_counter() - started, 1)
    log.info("update %s: %s %s", name, result.counters, result.error or "")
    return result


class _Status:
    def __init__(
        self, conn: sqlite3.Connection, config: Config, steps: list[str], limit: int | None
    ) -> None:
        self.conn = conn
        self.config = config
        self.limit = limit
        self.data: dict = {
            "state": "running",
            "started_at": utcnow(),
            "plan": steps,
            "step": None,
            "index": 0,
            "pending_before": 0,
            "target": 0,
            "steps": [],
        }
        self._write()

    def start(self, number: int, name: str) -> None:
        waiting = pending_count(self.conn, self.config, name) if name in QUEUED else 0
        target = waiting if self.limit is None else min(waiting, self.limit)
        self.data.update(step=name, index=number, pending_before=waiting, target=target)
        self._write()

    def add(self, result: StepResult) -> None:
        self.data["steps"].append(asdict(result))
        self._write()

    def finish(self, error: str | None) -> None:
        self.data.update(
            state="error" if error else "done", error=error, step=None, finished_at=utcnow()
        )
        self._write()

    def _write(self) -> None:
        """Ход работы — только подсказка для интерфейса: сбой записи не останавливает update."""
        try:
            payload = json.dumps(self.data, ensure_ascii=False).encode("utf-8")
            write_atomic(status_path(self.config), payload)
        except OSError:
            log.warning("update: не удалось записать состояние", exc_info=True)
