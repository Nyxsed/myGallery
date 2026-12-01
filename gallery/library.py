"""Состояние сервера: соединение, снимок выдачи, частоты тегов, профиль вкуса, кеш списков.

Все записи сервера идут через одно соединение. PRAGMA data_version на нём меняется
только от чужих коммитов (CLI, фоновый пересчёт), и тогда всё строится заново.
О своих изменениях сервер сообщает сам.
"""

import sqlite3
import threading
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from itertools import chain

from gallery import catalog, clouds, query, taste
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
        self._tags: dict[int, tuple[tuple[str, str], ...]] | None = None
        self._counts: Counter[tuple[str, str]] | None = None
        self._lists: dict[tuple, list[catalog.Item]] = {}
        self._profile: taste.Profile | None = None
        self._seen = -1

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    def snapshot(self) -> catalog.Snapshot:
        with self.lock:
            version = self.conn.execute("PRAGMA data_version").fetchone()[0]
            if version != self._seen:
                self._seen = version
                self._snapshot, self._tags, self._counts = None, None, None
                self._forget()
            if self._snapshot is None:
                self._snapshot = catalog.build_snapshot(self.conn, self.config.tagger)
            return self._snapshot

    def listing(
        self,
        filters: catalog.Filters,
        sort: str,
        descending: bool,
        seed: int,
        then: str | None = None,
    ) -> list[catalog.Item]:
        """Отсортированная выдача; кеш нужен, чтобы листать страницы без пересчёта.

        then="taste" — при равенстве главной сортировки выше те, что больше подходят по вкусу.
        """
        with self.lock:
            snapshot = self.snapshot()
            key = (filters, sort, descending, seed, then)
            if key not in self._lists:
                found = catalog.select(self.conn, self.config.tagger, snapshot, filters)
                while len(self._lists) >= CACHED_LISTS:
                    del self._lists[next(iter(self._lists))]
                found = self._ordered(found, filters, sort, descending, seed, then)
                self._lists[key] = found
            return self._lists[key]

    def _ordered(
        self,
        found: list[catalog.Item],
        filters: catalog.Filters,
        sort: str,
        descending: bool,
        seed: int,
        then: str | None = None,
    ) -> list[catalog.Item]:
        tiebreak = self._sort_values("taste") if then == "taste" and sort != "taste" else None
        found = catalog.sort_items(found, sort, descending, seed, self._sort_values(sort), tiebreak)
        if filters.cloud is not None:
            matched = self.cloud_matches(filters.cloud)
            found = catalog.rank_by_matches(found, matched, filters.cloud_ranked)
        if filters.suggest is not None:
            suggested = self.suggestions(filters.suggest)
            found = catalog.rank_by_matches(found, suggested, True)[: taste.SUGGEST_LIMIT]
        return found

    def count(self, filters: catalog.Filters) -> int:
        """Сколько картинок проходит фильтры; кеш списков не вытесняется."""
        with self.lock:
            snapshot = self.snapshot()
            found = catalog.select(self.conn, self.config.tagger, snapshot, filters)
            if filters.cloud is not None:
                matched = self.cloud_matches(filters.cloud)
                found = [item for item in found if item.id in matched]
            return len(found)

    def _sort_values(self, sort: str) -> dict[int, float] | None:
        if sort == "stars":
            return self.stars()
        if sort == "taste":
            return taste.scores(self.taste_profile(), self.tag_index())
        return None

    def stars(self) -> dict[int, int]:
        """image_id → звёзды; картинок без оценки здесь нет."""
        with self.lock:
            return {i: f.stars for i, f in catalog.load_flags(self.conn).items() if f.stars}

    def taste_profile(self) -> taste.Profile:
        """Что выделяет картинки с 4–5 звёздами на фоне галереи."""
        with self.lock:
            self.snapshot()
            if self._profile is None:
                self._profile = self._build_taste()
            return self._profile

    def _build_taste(self) -> taste.Profile:
        stars = self.stars()
        liked = sum(value in taste.LIKE_WEIGHTS for value in stars.values())
        if liked < taste.MIN_LIKED:  # индекс тегов строится долго: здесь он не нужен
            return taste.Profile(liked)
        index = self.tag_index()
        samples = taste.liked_weights(stars, index)
        return taste.build_profile(index, self.tag_counts(), samples, taste.MIN_LIKED)

    def collection_profile(self, collection: int) -> taste.Profile:
        with self.lock:
            index = self.tag_index()
            samples = dict.fromkeys(catalog.collection_ids(self.conn, collection), 1.0)
            return taste.build_profile(index, self.tag_counts(), samples, taste.MIN_MEMBERS)

    def suggestions(self, collection: int) -> dict[int, float]:
        """image_id → насколько картинка подходит в коллекцию; свои не предлагаются."""
        with self.lock:
            members = catalog.collection_ids(self.conn, collection)
            profile = self.collection_profile(collection)
            return taste.suggestions(profile, self.tag_index(), members)

    def _forget(self) -> None:
        """Сбрасывает всё, что зависит от ручных данных."""
        self._lists.clear()
        self._profile = None

    def cloud_matches(self, cloud: int) -> dict[int, int]:
        """image_id → число совпавших тегов; у несуществующего облака пусто."""
        with self.lock:
            tags = clouds.get_tags(self.conn, cloud)
            return clouds.matches(self.tag_index(), tags) if tags else {}

    def item(self, image_id: int) -> catalog.Item:
        item = self.snapshot().items.get(image_id)
        if item is None:
            raise NotVisible(image_id)
        return item

    def visible(self, ids: list[int]) -> list[int]:
        items = self.snapshot().items
        return [i for i in dict.fromkeys(ids) if i in items]

    def tag_index(self) -> dict[int, tuple[tuple[str, str], ...]]:
        """Теги картинок обычной галереи. Первый расчёт занимает несколько секунд."""
        with self.lock:
            snapshot = self.snapshot()
            if self._tags is None:
                self._tags = query.image_tags(self.conn, self.config.tagger, snapshot.labeled)
                self._counts = None
            return self._tags

    def tag_counts(self) -> Counter[tuple[str, str]]:
        """(имя, категория) → картинок во всей галерее."""
        with self.lock:
            index = self.tag_index()
            if self._counts is None:
                self._counts = _count(index.values())
            return self._counts

    def tag_counts_within(self, ids: set[int]) -> Counter[tuple[str, str]]:
        """То же только по картинкам из ids: какие теги есть в текущей выдаче."""
        with self.lock:
            index = self.tag_index()
            if len(ids) >= len(index) and index.keys() <= ids:
                return self.tag_counts()
            return _count(index.get(i, ()) for i in ids)

    @contextmanager
    def writing(self) -> Iterator[sqlite3.Connection]:
        """Транзакция для флагов, оценок и коллекций: снимок остаётся прежним."""
        with self.lock:
            self.snapshot()
            try:
                with transaction(self.conn):
                    yield self.conn
            finally:
                self._forget()

    def edit_tags(self, ids: list[int], change: Callable[[sqlite3.Connection, int], None]) -> None:
        """Правка тегов: от них зависят выдача и исключения, поэтому снимок строится заново."""
        with self.lock:
            with self.writing() as conn:
                for image_id in ids:
                    change(conn, image_id)
            self._snapshot = None
            self._refresh_tags(ids)
            self._forget()

    def _refresh_tags(self, ids: list[int]) -> None:
        """Обновляет в индексе только изменённые картинки: целиком он строится долго."""
        if self._tags is None:
            return
        labeled = self.snapshot().labeled  # чужой коммит мог сбросить индекс целиком
        if self._tags is None:
            return
        found = query.image_tags(self.conn, self.config.tagger, set(ids) & labeled, only=True)
        for image_id in ids:
            self._tags.pop(image_id, None)
        self._tags.update(found)
        self._counts = None


def _count(tags: Iterable[tuple[tuple[str, str], ...]]) -> Counter[tuple[str, str]]:
    return Counter(chain.from_iterable(tags))
