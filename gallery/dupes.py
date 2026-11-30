"""Поиск дублей: точные (одно содержимое по нескольким путям) и похожие по pHash."""

import sqlite3
from dataclasses import dataclass

import numpy as np

from gallery.walk import join_path

BLOCK = 512


@dataclass(frozen=True)
class DupeGroups:
    exact: list[list[str]]  # пути одного и того же содержимого
    similar: list[list[str]]  # по одному пути на каждую из похожих картинок


def find_dupes(conn: sqlite3.Connection, distance: int) -> DupeGroups:
    paths: dict[int, list[str]] = {}
    for row in conn.execute(
        """SELECT image_id, root, rel_path FROM files WHERE missing_since IS NULL
           ORDER BY path_key"""
    ):
        paths.setdefault(row["image_id"], []).append(join_path(row["root"], row["rel_path"]))
    exact = [group for group in paths.values() if len(group) > 1]
    hashed = [
        (row["id"], row["phash"])
        for row in conn.execute("SELECT id, phash FROM images WHERE phash IS NOT NULL ORDER BY id")
        if row["id"] in paths
    ]
    groups = group_similar(np.array([h for _, h in hashed], dtype=np.int64), distance)
    similar = [[paths[hashed[i][0]][0] for i in group] for group in groups]
    return DupeGroups(exact, similar)


def group_similar(hashes: np.ndarray, distance: int) -> list[list[int]]:
    """Связные группы индексов: расстояние Хэмминга ≤ distance, XOR + popcount блоками.

    Связь транзитивна: в группе соседи по цепочке похожи, а крайние могут отличаться сильнее.
    """
    values = hashes.astype(np.int64).view(np.uint64)
    parent = list(range(len(values)))
    for start in range(0, len(values), BLOCK):
        block = values[start : start + BLOCK]
        close = np.bitwise_count(block[:, None] ^ values[None, :]) <= distance
        rows, cols = np.nonzero(close)
        rows = rows + start
        upper = cols > rows
        for first, second in zip(rows[upper].tolist(), cols[upper].tolist(), strict=True):
            parent[_find(parent, second)] = _find(parent, first)
    groups: dict[int, list[int]] = {}
    for index in range(len(values)):
        groups.setdefault(_find(parent, index), []).append(index)
    return [group for group in groups.values() if len(group) > 1]


def _find(parent: list[int], index: int) -> int:
    while parent[index] != index:
        parent[index] = parent[parent[index]]
        index = parent[index]
    return index
