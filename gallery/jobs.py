"""Долгие задачи сервера: сервер не ждёт, интерфейс опрашивает состояние.

Калибровка идёт в фоновом потоке. update — отдельным процессом: после него освобождается
видеопамять, а сбой этапа не задевает сервер.
"""

import json
import logging
import os
import subprocess
import sys
import threading
from dataclasses import asdict
from pathlib import Path

from gallery import lockfile
from gallery.backup import backup_database
from gallery.calibrate import calibrate
from gallery.config import Config
from gallery.db import connect
from gallery.difficulty_stage import run_difficulty
from gallery.update import QUEUED, lock_path, pending_count, status_path

log = logging.getLogger(__name__)


class CalibrationJob:
    def __init__(self, config: Config) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._state: dict = {"state": "idle"}

    def status(self) -> dict:
        with self._lock:
            return dict(self._state)

    def start(self) -> bool:
        """False, если расчёт уже идёт."""
        with self._lock:
            if self._state["state"] == "running":
                return False
            self._state = {"state": "running"}
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
            return True

    def join(self, timeout: float | None = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    def _run(self) -> None:
        try:
            state = {"state": "done", **self._calculate()}
        except Exception as error:  # ошибка показывается в интерфейсе, сервер работает дальше
            log.exception("calibrate")
            state = {"state": "error", "error": str(error)}
        with self._lock:
            self._state = state

    def _calculate(self) -> dict:
        """Своё соединение: после записи оценок сервер увидит чужой коммит и обновит снимок."""
        backup_database(self.config)
        conn = connect(self.config.db_path)
        try:
            result = calibrate(conn, self.config)
            report = {**asdict(result), "enough": result.enough, "improved": result.improved}
            recalculated = None
            if result.saved:  # новые веса сразу применяются к оценкам
                recalculated = asdict(run_difficulty(conn, self.config))
            return {"report": report, "recalculated": recalculated}
        finally:
            conn.close()


PROJECT_DIR = Path(__file__).resolve().parent.parent


class UpdateJob:
    """Запуск `gallery update` и его состояние; видно и update, запущенный из терминала."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._process: subprocess.Popen | None = None

    @property
    def output_path(self) -> Path:
        return self.config.logs_dir / "update_output.log"

    def command(self) -> list[str]:
        if self.config.source is None:
            raise RuntimeError("неизвестен файл конфига")
        config = str(self.config.source)
        return [sys.executable, "-m", "gallery.cli", "--config", config, "update"]

    def start(self) -> bool:
        """False, если update уже идёт."""
        with self._lock:
            if self._running():
                return False
            command = self.command()
            self.config.logs_dir.mkdir(parents=True, exist_ok=True)
            # Состояние прошлого запуска не должно сойти за состояние нового.
            status_path(self.config).unlink(missing_ok=True)
            with open(self.output_path, "wb") as output:
                self._process = subprocess.Popen(
                    command,
                    cwd=PROJECT_DIR,
                    env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                )
            return True

    def _running(self) -> bool:
        if self._process is not None and self._process.poll() is None:
            return True
        return lockfile.holder(lock_path(self.config)) is not None

    def status(self) -> dict:
        with self._lock:
            running = self._running()  # раньше чтения: иначе можно увидеть старое состояние
            data = self._read()
            if running:
                return {**data, "state": "running", "done": self._done(data)}
            return self._finished(data)

    def _finished(self, data: dict) -> dict:
        if data.get("state") in ("done", "error"):
            return data
        failed = self._process is not None and self._process.returncode != 0
        if data.get("state") == "running" or failed:
            tail = self._output_tail()
            return {**data, "state": "error", "error": tail or "обновление прервано"}
        return {"state": "idle"}

    def _read(self) -> dict:
        try:
            return json.loads(status_path(self.config).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _done(self, data: dict) -> int:
        """Сколько картинок текущего этапа уже обработано."""
        if data.get("step") not in QUEUED:
            return 0
        conn = connect(self.config.db_path)
        try:
            left = pending_count(conn, self.config, data["step"])
        finally:
            conn.close()
        return max(0, min(data["target"], data["pending_before"] - left))

    def _output_tail(self) -> str:
        try:
            text = self.output_path.read_bytes()[-2000:].decode("utf-8", errors="replace")
        except OSError:
            return ""
        return "\n".join(text.strip().splitlines()[-5:])
