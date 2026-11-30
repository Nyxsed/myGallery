"""Калибровка в фоновом потоке: сервер не ждёт, интерфейс опрашивает состояние."""

import logging
import threading
from dataclasses import asdict

from gallery.calibrate import calibrate
from gallery.config import Config
from gallery.db import connect
from gallery.difficulty_stage import run_difficulty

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
