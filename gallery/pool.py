"""Пул процессов для CPU-этапов."""

from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from itertools import islice


def run_pool[T, R](worker: Callable[[T], R], tasks: Iterable[T], workers: int) -> Iterator[R]:
    """Результаты по мере готовности. Очередь ограничена: Ctrl+C не ждёт все задачи."""
    if workers == 1:
        yield from map(worker, tasks)
        return
    iterator = iter(tasks)
    pool = ProcessPoolExecutor(max_workers=workers)
    try:
        running = {pool.submit(worker, task) for task in islice(iterator, workers * 4)}
        while running:
            done, running = wait(running, return_when=FIRST_COMPLETED)
            running |= {pool.submit(worker, task) for task in islice(iterator, len(done))}
            for future in done:
                yield future.result()
    finally:
        pool.shutdown(cancel_futures=True)
