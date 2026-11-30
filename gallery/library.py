"""Состояние сервера: общее соединение, снимок выдачи, частоты тегов и кеш списков.

Все записи сервера идут через одно соединение. PRAGMA data_version на нём меняется
только от чужих коммитов (CLI, фоновый пересчёт), и тогда всё строится заново.
О своих изменениях сервер сообщает сам.
"""

import sqlite3
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from gallery import catalog, query
from gallery.config import Config
from gallery.db import connect, transaction

CACHED_LISTS = 8


class NotVisible(LookupError):
    """Картинки нет или она не входит в выдачу: снаружи это неразличимо."""


class Library:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.conn = connect(config.db_path, shared=True)
        self.lock = threading.RLock()
        self._snapshot: catalog.Snapshot | None = None
        self._counts: Counter[tuple[str, str]] | None = None
        self._lists: dict[tuple, list[catalog.Item]] = {}
        self._seen = -1

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    def snapshot(self) -> catalog.Snapshot:
        with self.lock:
            version = self.conn.execute("PRAGMA data_version").fetchone()[0]
            if version != self._seen:
                self._seen = version
                self._snapshot, self._counts = None, None
                self._lists.clear()
            if self._snapshot is None:
                self._snapshot = catalog.build_snapshot(self.conn, self.config.tagger)
            return self._snapshot

    def listing(
        self, filters: catalog.Filters, sort: str, descending: bool, seed: int
    ) -> list[catalog.Item]:
        """Отсортированная выдача; кеш нужен, чтобы листать страницы без пересчёта."""
        with self.lock:
            snapshot = self.snapshot()
            key = (filters, sort, descending, seed)
            if key not in self._lists:
                found = catalog.select(self.conn, self.config.tagger, snapshot, filters)
                while len(self._lists) >= CACHED_LISTS:
                    del self._lists[next(iter(self._lists))]
                self._lists[key] = catalog.sort_items(found, sort, descending, seed)
            return self._lists[key]

    def item(self, image_id: int) -> catalog.Item:
        item = self.snapshot().items.get(image_id)
        if item is None:
            raise NotVisible(image_id)
        return item

    def visible(self, ids: list[int]) -> list[int]:
        items = self.snapshot().items
        return [i for i in dict.fromkeys(ids) if i in items]

    def tag_counts(self) -> Counter[tuple[str, str]]:
        """(имя, категория) → картинок. Первый расчёт занимает несколько секунд."""
        with self.lock:
            snapshot = self.snapshot()
            if self._counts is None:
                rows = query.tag_counts(self.conn, self.config.tagger, set(snapshot.items))
                self._counts = Counter({(name, category): n for name, category, n in rows})
            return self._counts

    @contextmanager
    def writing(self) -> Iterator[sqlite3.Connection]:
        """Транзакция для флагов, оценок и коллекций: снимок остаётся прежним."""
        with self.lock:
            self.snapshot()
            try:
                with transaction(self.conn):
                    yield self.conn
            finally:
                self._lists.clear()

    def edit_tags(self, ids: list[int], change: Callable[[sqlite3.Connection, int], None]) -> None:
        """Правка тегов: от них зависят выдача и исключения, поэтому снимок строится заново."""
        with self.lock:
            before = self._tags_of(ids)
            with self.writing() as conn:
                for image_id in ids:
                    change(conn, image_id)
            self._snapshot = None
            self._update_counts(ids, before)

    def _tags_of(self, ids: list[int]) -> dict[int, set[tuple[str, str]]]:
        """Теги картинок из выдачи; у остальных — пусто, они в частотах не участвуют."""
        if self._counts is None:
            return {}
        items = self.snapshot().items
        tagger = self.config.tagger
        return {
            i: {(t.name, t.category) for t in query.effective_tags(self.conn, tagger, i)}
            if i in items
            else set()
            for i in ids
        }

    def _update_counts(self, ids: list[int], before: dict[int, set[tuple[str, str]]]) -> None:
        self.snapshot()  # чужой коммит мог сбросить частоты: тогда они посчитаются заново
        if self._counts is None or not before:
            return
        after = self._tags_of(ids)
        for image_id in ids:
            self._counts.subtract(before[image_id])
            self._counts.update(after[image_id])
        self._counts = +self._counts  # нули убираются
