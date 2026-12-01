"""Связи по тегам: похожие картинки и список персонажей.

Как и gallery/taste.py, работает с индексом тегов обычной галереи. Чистые функции.
"""

import math
from collections.abc import Collection, Mapping
from dataclasses import dataclass

from gallery.clouds import TagIndex
from gallery.taste import Pair, TagCounts

CHARACTER_BOOST = 2.0  # общий персонаж важнее общей детали
MIN_SIMILARITY = 0.1
MIN_SHARED = 2  # общего персонажа хватает и одного
_IGNORED = ("rating",)


@dataclass(frozen=True)
class Similar:
    image_id: int
    similarity: float  # 0–1
    shared: tuple[Pair, ...]  # общие теги, от самых редких


def _weights(counts: TagCounts, total: int) -> dict[Pair, float]:
    """Редкий тег весит больше; тег, который есть у всех, не значит ничего."""
    return {
        pair: math.log(total / count) * (CHARACTER_BOOST if pair[1] == "character" else 1.0)
        for pair, count in counts.items()
        if count and pair[1] not in _IGNORED
    }


def similar_by_tags(index: TagIndex, counts: TagCounts, image_id: int, limit: int) -> list[Similar]:
    """Ближайшие по косинусу взвешенных тегов: персонаж, одежда, сюжет."""
    if image_id not in index:
        return []
    weights = _weights(counts, len(index))
    origin = {pair: weights[pair] for pair in index[image_id] if weights.get(pair, 0) > 0}
    norm = _norm(origin.values())
    found = []
    for other, pairs in index.items():
        if other == image_id:
            continue
        shared = [pair for pair in pairs if pair in origin]
        if len(shared) < MIN_SHARED and not any(p[1] == "character" for p in shared):
            continue
        product = sum(origin[pair] ** 2 for pair in shared)
        similarity = product / (norm * _norm(weights.get(pair, 0.0) for pair in pairs))
        if similarity >= MIN_SIMILARITY:
            shared.sort(key=lambda pair: (-origin[pair], pair))
            found.append(Similar(other, similarity, tuple(shared)))
    found.sort(key=lambda s: (-s.similarity, s.image_id))
    return found[:limit]


def _norm(values) -> float:
    return math.sqrt(sum(value * value for value in values))


@dataclass(frozen=True)
class Character:
    name: str
    count: int
    liked: int  # из них с 4–5 звёздами
    cover: int


def characters(
    index: TagIndex, stars: Mapping[int, int], hidden: Collection[int]
) -> list[Character]:
    """Персонажи по числу картинок. Скрытые не считаются, как и в обычной выдаче."""
    found: dict[str, list[tuple[tuple, int]]] = {}
    for image_id, pairs in index.items():
        if image_id in hidden:
            continue
        names = [name for name, category in pairs if category == "character"]
        if not names:
            continue
        solo = any(name == "solo" for name, _ in pairs)
        # Обложка: с большими звёздами, лучше одиночная, потом самая новая.
        key = (stars.get(image_id, 0), solo, -len(names), image_id)
        for name in names:
            found.setdefault(name, []).append((key, image_id))
    result = [
        Character(
            name,
            len(images),
            sum(1 for key, _ in images if key[0] >= 4),
            max(images)[1],
        )
        for name, images in found.items()
    ]
    return sorted(result, key=lambda c: (-c.count, c.name))
