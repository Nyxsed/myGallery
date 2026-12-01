"""Lock-файл с PID: не даёт запустить два update одновременно.

Кроме PID хранится время запуска процесса: Windows выдаёт освободившиеся номера заново.
os.kill(pid, 0) здесь не годится: в Windows он посылает процессу Ctrl+C.
"""

import ctypes
import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path

_QUERY_LIMITED = 0x1000
_STILL_ACTIVE = 259
_ACCESS_DENIED = 5
_FRESH_SECONDS = 10  # только что созданный файл может быть ещё пустым


class Busy(Exception):
    """Блокировка занята живым процессом."""

    def __init__(self, pid: int | None) -> None:
        super().__init__(f"update уже идёт (процесс {pid or 'неизвестен'})")
        self.pid = pid


def process_started(pid: int) -> int | None:
    """Метка времени запуска живого процесса; None — процесса нет. 0 — время недоступно."""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return None
        except PermissionError:
            pass
        return 0
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    handle = kernel.OpenProcess(_QUERY_LIMITED, False, pid)
    if not handle:
        return 0 if ctypes.get_last_error() == _ACCESS_DENIED else None
    try:
        return _started_of(kernel, wintypes.HANDLE(handle))
    finally:
        kernel.CloseHandle(wintypes.HANDLE(handle))


def _started_of(kernel: ctypes.WinDLL, handle: wintypes.HANDLE) -> int | None:
    code = wintypes.DWORD()
    if kernel.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value != _STILL_ACTIVE:
        return None
    times = [wintypes.FILETIME() for _ in range(4)]
    if not kernel.GetProcessTimes(handle, *map(ctypes.byref, times)):
        return 0
    return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime


def holder(path: Path) -> int | None:
    """PID живого владельца блокировки или None."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        pid, born = int(data["pid"]), int(data["born"])
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        return 0 if _is_fresh(path) else None
    now = process_started(pid)
    if now is None or (now and born and now != born):
        return None
    return pid


def _is_fresh(path: Path) -> bool:
    try:
        return time.time() - path.stat().st_mtime < _FRESH_SECONDS
    except OSError:
        return False


@contextmanager
def locked(path: Path) -> Iterator[None]:
    _acquire(path)
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


def _acquire(path: Path) -> None:
    record = {"pid": os.getpid(), "born": process_started(os.getpid()) or 0}
    for _ in range(2):  # вторая попытка — после удаления брошенного файла
        try:
            with open(path, "x", encoding="utf-8") as file:
                json.dump(record, file)
            return
        except FileExistsError:
            owner = holder(path)
            if owner is not None:
                raise Busy(owner or None) from None
            path.unlink(missing_ok=True)
    raise Busy(None)
