"""Снимок выдачи в памяти: фильтры, сортировка и похожие картинки для веб-интерфейса.

В снимок попадают только картинки с доступным файлом, прошедшие query.restricted_ids.
Всё, что показывает сервер, берётся отсюда.
"""

import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

import numpy as np

from gallery import query, stages
from gallery.config import AXES, TaggerConfig
from gallery.phash import hamming
from gallery.walk import join_path

SCORE_NAMES = ("difficulty", *AXES)
# stars и taste берут значения извне: они не входят в снимок (см. sort_items).
VALUE_SORTS = ("stars", "taste")
SORTS = (*SCORE_NAMES, *VALUE_SORTS, "mtime", "added", "name", "size", "random")
MONO_TAGS = "monochrome|greyscale"
COMIC_TAGS = "comic|4koma"
SIMILAR_DISTANCE = 20  # у случайной пары расстояние pHash около 32
_MASK = (1 << 64) - 1


@dataclass(frozen=True)
class Item:
    id: int
    sha256: str
    width: int | None
    height: int | None
    added: str
    phash: int | None
    path: str  # первый непропавший путь
    size: int
    mtime_ns: int
    scores: dict[str, float] = field(default_factory=dict)  # пусто, если не оценена
    level: int | None = None
    kind: str | None = None

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1].lower()


@dataclass(frozen=True)
class Filters:
    q: str = ""
    folder: str = ""
    levels: frozenset[int] = frozenset()
    ranges: tuple[tuple[str, float, float], ...] = ()  # (оценка, от, до)
    kind: str = ""
    mono: bool = False
    stars: str = ""  # "none" — без оценки, "1"…"5" — не меньше стольких звёзд
    hide_drawn: bool = False
    show_hidden: bool = False
    hide_unsuitable: bool = False
    collection: int | None = None
    unlabeled: bool = False  # категория «Неразмеченные» вместо обычной галереи
    cloud: int | None = None  # облако тегов; отбор делает rank_by_matches
    cloud_ranked: bool = True  # False — только отбор, порядок задаёт сортировка
    suggest: int | None = None  # предложения в эту коллекцию; отбор делает library.py


@dataclass(frozen=True)
class Flags:
    stars: int = 0  # «насколько нравится», 1–5; 0 — без оценки
    hidden: bool = False
    drawn: bool = False
    note: str = ""


@dataclass
class Snapshot:
    items: dict[int, Item]
    restricted: set[int]
    mono: set[int]
    comic: set[int]
    unlabeled: set[int] = field(default_factory=set)
    terms: dict[query.Term, set[int]] = field(default_factory=dict)  # кеш запросов по тегам

    @property
    def labeled(self) -> set[int]:
        """Обычная галерея: всё, кроме неразмеченных."""
        return set(self.items) - self.unlabeled


def build_snapshot(conn: sqlite3.Connection, tagger: TaggerConfig) -> Snapshot:
    restricted = query.restricted_ids(conn)
    items = _load_items(conn, restricted)
    visible = set(items)
    mono = _flagged(conn, "is_grayscale") & visible
    mono |= _match_any(conn, tagger, MONO_TAGS, visible)
    comic = _flagged(conn, "likely_comic") & visible
    comic |= _match_any(conn, tagger, COMIC_TAGS, visible)
    return Snapshot(items, restricted, mono, comic, query.unlabeled_ids(conn) & visible)


def _load_items(conn: sqlite3.Connection, restricted: set[int]) -> dict[int, Item]:
    scores = {row["image_id"]: row for row in conn.execute("SELECT * FROM difficulty")}
    rows = conn.execute(
        f"""SELECT i.id, i.sha256, i.width, i.height, i.first_seen, i.phash,
                   f.root, f.rel_path, f.size, f.mtime_ns
            FROM images i JOIN files f ON f.image_id = i.id AND f.missing_since IS NULL
            WHERE {stages.ACTIVE} ORDER BY i.id, f.id"""
    )
    items: dict[int, Item] = {}
    for row in rows:
        image_id = row["id"]
        if image_id in restricted or image_id in items:
            continue
        score = scores.get(image_id)
        items[image_id] = Item(
            id=image_id,
            sha256=row["sha256"],
            width=row["width"],
            height=row["height"],
            added=row["first_seen"],
            phash=row["phash"],
            path=join_path(row["root"], row["rel_path"]),
            size=row["size"],
            mtime_ns=row["mtime_ns"],
            scores=_scores_of(score),
            level=score["level"] if score else None,
            kind=score["kind"] if score else None,
        )
    return items


def _scores_of(row: sqlite3.Row | None) -> dict[str, float]:
    if row is None:
        return {}
    return {"difficulty": row["score"], **{axis: row[axis] for axis in AXES}}


def _flagged(conn: sqlite3.Connection, metric: str) -> set[int]:
    rows = conn.execute("SELECT image_id FROM metrics WHERE name = ? AND value >= 0.5", (metric,))
    return {row[0] for row in rows}


def _match_any(
    conn: sqlite3.Connection, tagger: TaggerConfig, text: str, base: set[int]
) -> set[int]:
    return query.filter_ids(conn, tagger, query.parse_query(text), base)


def load_flags(conn: sqlite3.Connection) -> dict[int, Flags]:
    rows = conn.execute("SELECT * FROM image_flags")
    return {
        row["image_id"]: Flags(
            row["stars"], bool(row["hidden"]), bool(row["drawn"]), row["note"] or ""
        )
        for row in rows
    }


def select(
    conn: sqlite3.Connection, tagger: TaggerConfig, snapshot: Snapshot, filters: Filters
) -> list[Item]:
    """Картинки снимка, прошедшие все фильтры (без сортировки)."""
    ids = set(snapshot.unlabeled) if filters.unlabeled else snapshot.labeled
    for term in query.parse_query(filters.q):
        matched = _term_ids(conn, tagger, snapshot, term)
        ids = ids - matched if term.negated else ids & matched
    if filters.mono:
        ids &= snapshot.mono
    if filters.hide_unsuitable:
        ids -= snapshot.comic
    if filters.collection is not None:
        ids &= collection_ids(conn, filters.collection)
    flags = load_flags(conn)
    folder = filters.folder.replace("\\", "/").strip("/").lower()
    return [
        item
        for item in (snapshot.items[i] for i in ids)
        if _flags_pass(flags.get(item.id, Flags()), filters)
        and _scores_pass(item, filters)
        and (not folder or f"/{folder}/" in f"/{item.path.lower()}")
    ]


def _term_ids(
    conn: sqlite3.Connection, tagger: TaggerConfig, snapshot: Snapshot, term: query.Term
) -> set[int]:
    """Картинки, у которых есть любой из тегов условия; знак учитывает вызывающий."""
    positive = query.Term(term.names)
    if positive not in snapshot.terms:
        base = set(snapshot.items)
        snapshot.terms[positive] = query.filter_ids(conn, tagger, [positive], base)
    return snapshot.terms[positive]


def collection_ids(conn: sqlite3.Connection, collection: int) -> set[int]:
    rows = conn.execute(
        "SELECT image_id FROM collection_items WHERE collection_id = ?", (collection,)
    )
    return {row[0] for row in rows}


def _flags_pass(flags: Flags, filters: Filters) -> bool:
    if flags.hidden and not filters.show_hidden:
        return False
    if filters.stars == "none":
        if flags.stars:
            return False
    elif filters.stars and flags.stars < int(filters.stars):
        return False
    return not (filters.hide_drawn and flags.drawn)


def _scores_pass(item: Item, filters: Filters) -> bool:
    """Неоценённая картинка не проходит ни один фильтр по оценкам."""
    if filters.levels and item.level not in filters.levels:
        return False
    if filters.kind and item.kind != filters.kind:
        return False
    return all(
        name in item.scores and low <= item.scores[name] <= high
        for name, low, high in filters.ranges
    )


def shuffle_key(image_id: int, seed: int) -> int:
    """Перемешивание splitmix64: порядок зависит только от id и seed."""
    value = (image_id + seed * 0x9E3779B97F4A7C15) & _MASK
    value = ((value ^ (value >> 30)) * 0xBF58476D1CE4E5B9) & _MASK
    value = ((value ^ (value >> 27)) * 0x94D049BB133111EB) & _MASK
    return value ^ (value >> 31)


def sort_items(
    items: list[Item],
    sort: str,
    descending: bool = False,
    seed: int = 0,
    values: Mapping[int, float] | None = None,
    tiebreak: Mapping[int, float] | None = None,
) -> list[Item]:
    """Порядок полностью определён (при равенстве — по id). Неоценённые всегда в конце.

    values — значения для сортировок из VALUE_SORTS: image_id → число.
    tiebreak — вторичный ключ: при равенстве главного сначала картинки с большим значением
    (например, «может понравиться»); без него равные идут по id.
    """
    ties = _tie_keys(items, tiebreak)
    if tiebreak is not None and descending:
        ties = {image_id: -rank for image_id, rank in ties.items()}  # список развернётся
    if sort in VALUE_SORTS:
        found = values or {}
        return _by_value(items, lambda item: found.get(item.id), descending, ties, tiebreak)
    if sort == "random":
        return sorted(items, key=lambda item: shuffle_key(item.id, seed))
    if sort in SCORE_NAMES:
        return _by_value(items, lambda item: item.scores.get(sort), descending, ties, tiebreak)
    attribute = {"mtime": "mtime_ns", "added": "added", "name": "name", "size": "size"}[sort]
    return sorted(items, key=lambda i: (getattr(i, attribute), ties[i.id]), reverse=descending)


def _tie_keys(items: list[Item], tiebreak: Mapping[int, float] | None) -> dict[int, int]:
    """Ключ для равных значений: id или место в порядке «больше tiebreak — раньше»."""
    if tiebreak is None:
        return {item.id: item.id for item in items}
    order = sorted(items, key=lambda item: (-tiebreak.get(item.id, float("-inf")), item.id))
    return {item.id: position for position, item in enumerate(order)}


def _by_value(
    items: list[Item],
    value: Callable[[Item], float | None],
    descending: bool,
    ties: Mapping[int, int],
    tiebreak: Mapping[int, float] | None = None,
) -> list[Item]:
    rated = [item for item in items if value(item) is not None]
    rest = [item for item in items if value(item) is None]
    rated.sort(key=lambda item: (value(item), ties[item.id]), reverse=descending)
    # Неоценённые идут после всех; их порядок не разворачивается вместе со списком.
    order = _tie_keys(rest, tiebreak) if tiebreak is not None else ties
    rest.sort(key=lambda item: order[item.id])
    return rated + rest


def rank_by_matches(items: list[Item], matches: Mapping[int, float], ranked: bool) -> list[Item]:
    """Оставляет картинки из matches; ranked — сначала с большим числом совпадений.

    Сортировка устойчивая: при равном числе совпадений прежний порядок сохраняется.
    """
    found = [item for item in items if item.id in matches]
    return sorted(found, key=lambda item: -matches[item.id]) if ranked else found


def similar(snapshot: Snapshot, image_id: int, count: int) -> list[tuple[Item, int]]:
    """Ближайшие по pHash: (картинка, расстояние), от самых похожих."""
    origin = snapshot.items.get(image_id)
    if origin is None or origin.phash is None:
        return []
    others = [
        i
        for i in snapshot.items.values()
        if i.phash is not None and i.id != image_id and i.id not in snapshot.unlabeled
    ]
    if not others:
        return []
    hashes = np.array([i.phash for i in others], dtype=np.int64).view(np.uint64)
    mine = np.array([origin.phash], dtype=np.int64).view(np.uint64)[0]
    close = np.flatnonzero(np.bitwise_count(hashes ^ mine) <= SIMILAR_DISTANCE)
    found = [(others[i], hamming(origin.phash, others[i].phash)) for i in close.tolist()]
    return sorted(found, key=lambda pair: (pair[1], pair[0].id))[:count]
