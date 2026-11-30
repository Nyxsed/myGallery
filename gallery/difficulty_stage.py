"""Этап difficulty: признаки из базы, пересчёт всех оценок, выборки и ручные оценки.

Перцентили глобальные, поэтому оценки всегда пересчитываются целиком: это дёшево.
Картинки, исключённые из выдачи (query.restricted_ids), не оцениваются, не участвуют
в перцентилях и не попадают ни в одну выборку.
"""

import json
import logging
import sqlite3
from collections import Counter
from dataclasses import dataclass, field

import numpy as np

from gallery import query, stages
from gallery.config import AXES, Config, ConfigError
from gallery.db import transaction, utcnow
from gallery.difficulty import Features, Scores, build_features, compute_scores

log = logging.getLogger(__name__)

WEIGHTS_FORMAT = 1


@dataclass
class DifficultySummary:
    scored: int = 0
    excluded: int = 0  # исключены из выдачи
    waiting: int = 0  # нет метрик или тегов
    weights: str = "start"
    levels: dict[int, int] = field(default_factory=dict)
    kinds: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Row:
    image_id: int
    sha256: str
    path: str
    score: float
    level: int
    lines: float
    tone: float
    subject: float
    kind: str
    components: dict[str, dict[str, float]]


def load_features(conn: sqlite3.Connection, config: Config) -> tuple[Features, int, int]:
    """Признаки доступных картинок с метриками и тегами; ещё — сколько исключено и ждёт."""
    active = set(stages.active(conn))
    restricted = query.restricted_ids(conn)
    allowed = active - restricted
    metric_names = [n for group in config.difficulty.pixel_weights.values() for n in group]
    values = _metric_values(conn, metric_names)
    ready = allowed & _done(conn, "tag", stages.version_of("tag", config.tagger.model))
    for name in metric_names:
        ready &= values[name].keys()
    ids = np.array(sorted(ready), dtype=np.int64)
    metrics = {n: np.array([values[n][i] for i in ids.tolist()]) for n in metric_names}
    tags = query.tag_scores(conn, config.tagger, _tag_names(config))
    features = build_features(config.difficulty, ids, metrics, tags)
    return features, len(active & restricted), len(allowed - ready)


def _tag_names(config: Config) -> set[str]:
    weights = config.difficulty.tag_weights.values()
    return {name for group in weights for key in group for name in key.split("|")}


def _done(conn: sqlite3.Connection, stage: str, version: str) -> set[int]:
    rows = conn.execute(
        "SELECT image_id FROM stage_runs WHERE stage = ? AND version = ? AND error IS NULL",
        (stage, version),
    )
    return {row[0] for row in rows}


def _metric_values(conn: sqlite3.Connection, names: list[str]) -> dict[str, dict[int, float]]:
    """Значения метрик, посчитанных текущей версией этапа."""
    current = _done(conn, "metrics", stages.STAGES["metrics"])
    result: dict[str, dict[int, float]] = {name: {} for name in names}
    marks = ",".join("?" * len(names))
    rows = conn.execute(f"SELECT image_id, name, value FROM metrics WHERE name IN ({marks})", names)
    for image_id, name, value in rows:
        if image_id in current:
            result[name][image_id] = value
    return result


def kinds_of(conn: sqlite3.Connection, config: Config, ids: np.ndarray) -> list[str]:
    """Метка вида: photo важнее pixel_art; остальное — рисунок."""
    rules = config.difficulty.kind_tags
    scores = query.tag_scores(conn, config.tagger, {n for rule in rules.values() for n in rule})
    result = []
    for image_id in ids.tolist():
        matched = (
            kind
            for kind in ("photo", "pixel_art")
            if any(scores[n].get(image_id, 0.0) >= t for n, t in rules.get(kind, {}).items())
        )
        result.append(next(matched, "drawing"))
    return result


def load_weights(config: Config) -> dict | None:
    """Веса после калибровки или None, если калибровки не было."""
    path = config.weights_path
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["format"] != WEIGHTS_FORMAT:
            raise ValueError(f"неизвестный формат {data['format']}")
        data["features"] = {str(k): float(v) for k, v in data["features"].items()}
        str(data["created_at"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise ConfigError(f"Не удалось прочитать {path.as_posix()}: {error}") from error
    return data


def run_difficulty(
    conn: sqlite3.Connection, config: Config, dry_run: bool = False, start_weights: bool = False
) -> DifficultySummary:
    """Пересчитывает оценки всех картинок и заменяет таблицу одной транзакцией."""
    weights = None if start_weights else load_weights(config)
    features, excluded, waiting = load_features(conn, config)
    fitted = weights["features"] if weights else None
    if fitted is not None:
        _check_fitted(fitted, features)
    scores = compute_scores(config.difficulty, features, fitted)
    kinds = kinds_of(conn, config, features.ids)
    label = f"calibrated {weights['created_at']}" if weights else "start"
    if not dry_run:
        version = stages.DIFFICULTY_VERSION + ("+" + label if weights else "")
        _store(conn, features.ids, scores, kinds, version)
    return DifficultySummary(
        scored=len(features.ids),
        excluded=excluded,
        waiting=waiting,
        weights=label,
        levels=dict(sorted(Counter(scores.levels.tolist()).items())),
        kinds=dict(sorted(Counter(kinds).items())),
    )


def _check_fitted(fitted: dict[str, float], features: Features) -> None:
    unknown = sorted(set(fitted) - set(features.columns))
    new = sorted(set(features.columns) - set(fitted))
    if unknown or new:
        log.warning("веса калибровки: лишние %s, без веса %s", unknown, new)
        print(
            f"Внимание: список признаков изменился после калибровки (без веса: {len(new)}, "
            f"лишних: {len(unknown)}). Запусти gallery calibrate заново."
        )


def _store(
    conn: sqlite3.Connection, ids: np.ndarray, scores: Scores, kinds: list[str], version: str
) -> None:
    """difficulty — вычисленные данные: строки заменяются целиком."""
    columns = zip(
        ids.tolist(),
        scores.total.tolist(),
        scores.levels.tolist(),
        *(scores.axes[a].tolist() for a in AXES),
        kinds,
        scores.components,
        strict=True,
    )
    rows = [
        (
            image_id,
            round(total, 3),
            level,
            *(round(v, 3) for v in (lines, tone, subject)),
            kind,
            version,
            json.dumps(parts, ensure_ascii=False, separators=(",", ":")),
        )
        for image_id, total, level, lines, tone, subject, kind, parts in columns
    ]
    started = utcnow()
    with transaction(conn):
        conn.execute("DELETE FROM difficulty")
        conn.executemany(
            """INSERT INTO difficulty
               (image_id, score, level, lines, tone, subject, kind, version, components)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            rows,
        )
    log.info("difficulty: записано %d строк (%s), начато %s", len(rows), version, started)


def scored_rows(conn: sqlite3.Connection, allowed: set[int] | None = None) -> list[Row]:
    """Оценённые доступные картинки от простых к сложным.

    Исключение из выдачи проверяется и здесь: теги могли измениться после расчёта.
    """
    visible = set(stages.active(conn)) - query.restricted_ids(conn)
    if allowed is not None:
        visible &= allowed
    rows = conn.execute(
        """SELECT d.*, i.sha256 FROM difficulty d JOIN images i ON i.id = d.image_id
           ORDER BY d.score, d.image_id"""
    ).fetchall()
    return [_row(conn, row) for row in rows if row["image_id"] in visible]


def _row(conn: sqlite3.Connection, row: sqlite3.Row) -> Row:
    return Row(
        image_id=row["image_id"],
        sha256=row["sha256"],
        path=stages.live_paths(conn, row["image_id"])[0],
        score=row["score"],
        level=row["level"],
        lines=row["lines"],
        tone=row["tone"],
        subject=row["subject"],
        kind=row["kind"],
        components=json.loads(row["components"]),
    )


def easiest(
    conn: sqlite3.Connection,
    config: Config,
    count: int,
    tags: str | None = None,
    level: int | None = None,
) -> list[Row]:
    allowed = None
    if tags and (terms := query.parse_query(tags)):
        allowed = query.search_ids(conn, config.tagger, terms)
    rows = scored_rows(conn, allowed)
    return [row for row in rows if level is None or row.level == level][:count]


def rate(conn: sqlite3.Connection, image_id: int, value: int) -> None:
    """Ручная оценка пользователя: повторная заменяет прежнюю."""
    if image_id in query.restricted_ids(conn):
        raise ValueError("эта картинка исключена из выдачи, она не оценивается")
    store_rating(conn, image_id, value)


def store_rating(conn: sqlite3.Connection, image_id: int, value: int) -> None:
    """Запись без проверки исключения из выдачи: её делает вызывающий."""
    if value not in (1, 2, 3):
        raise ValueError("оценка: 1, 2 или 3")
    conn.execute(
        "INSERT OR REPLACE INTO ratings (image_id, value, rated_at) VALUES (?, ?, ?)",
        (image_id, value, utcnow()),
    )


def ratings(conn: sqlite3.Connection) -> dict[int, int]:
    return dict(conn.execute("SELECT image_id, value FROM ratings").fetchall())
