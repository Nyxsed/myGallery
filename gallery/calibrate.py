"""Калибровка весов по оценкам пользователя (ридж-регрессия на numpy) и подбор картинок.

Калибруется только общий балл: оценка пользователя — одно число. Три отдельные
оценки остаются на весах из конфига.
"""

import json
import sqlite3
from dataclasses import dataclass, field

import numpy as np

from gallery.config import AXES, Config
from gallery.db import utcnow
from gallery.difficulty import Features, compute_scores, percentiles
from gallery.difficulty_stage import WEIGHTS_FORMAT, Row, load_features, ratings, scored_rows

ALPHAS = (0.03, 0.1, 0.3, 1.0, 3.0, 10.0, 30.0)
FOLDS = 5
SEED = 0
SUGGEST_POOL = 1500  # из скольких картинок каждого уровня выбирать для оценки


@dataclass
class CalibrationResult:
    count: int  # сколько оценок пригодно
    required: int
    before: float = 0.0  # Spearman стартовой формулы
    after: float = 0.0  # Spearman регрессии на отложенных картинках
    alpha: float = 0.0
    weights: dict[str, float] = field(default_factory=dict)
    intercept: float = 0.0
    saved: str | None = None

    @property
    def enough(self) -> bool:
        return self.count >= self.required

    @property
    def improved(self) -> bool:
        return self.enough and self.after > self.before


def spearman(first: np.ndarray, second: np.ndarray) -> float:
    """Ранговая корреляция; 0, если у одного из рядов все значения равны."""
    a, b = percentiles(first), percentiles(second)
    if a.size < 2 or np.ptp(a) == 0 or np.ptp(b) == 0:
        return 0.0
    return float(np.corrcoef(a, b)[0, 1])


def ridge_fit(x: np.ndarray, y: np.ndarray, alpha: float) -> tuple[np.ndarray, float]:
    """Веса и свободный член; свободный член не штрафуется."""
    x_mean, y_mean = x.mean(axis=0), y.mean()
    centered = x - x_mean
    gram = centered.T @ centered + alpha * np.eye(x.shape[1])
    weights = np.linalg.solve(gram, centered.T @ (y - y_mean))
    return weights, float(y_mean - x_mean @ weights)


def _folds(size: int, count: int) -> list[np.ndarray]:
    order = np.random.default_rng(SEED).permutation(size)
    return [part for part in np.array_split(order, min(count, size)) if part.size]


def _predict_out_of_fold(x: np.ndarray, y: np.ndarray, alpha: float) -> np.ndarray:
    result = np.zeros(len(y))
    for test in _folds(len(y), FOLDS):
        train = np.setdiff1d(np.arange(len(y)), test)
        weights, intercept = ridge_fit(x[train], y[train], alpha)
        result[test] = x[test] @ weights + intercept
    return result


def choose_alpha(x: np.ndarray, y: np.ndarray) -> float:
    """Сила штрафа с наименьшей ошибкой на кросс-валидации."""
    errors = [float(((_predict_out_of_fold(x, y, a) - y) ** 2).mean()) for a in ALPHAS]
    return ALPHAS[int(np.argmin(errors))]


def held_out_predictions(x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Вложенная кросс-валидация: alpha тоже подбирается без отложенных картинок."""
    result = np.zeros(len(y))
    for test in _folds(len(y), FOLDS):
        train = np.setdiff1d(np.arange(len(y)), test)
        weights, intercept = ridge_fit(x[train], y[train], choose_alpha(x[train], y[train]))
        result[test] = x[test] @ weights + intercept
    return result


def feature_matrix(features: Features) -> tuple[list[str], np.ndarray]:
    names = sorted(features.columns)
    return names, np.column_stack([features.columns[n] for n in names])


def calibrate(conn: sqlite3.Connection, config: Config, dry_run: bool = False) -> CalibrationResult:
    """Сохраняет веса, только если на отложенных картинках стало лучше стартовой формулы."""
    features, _, _ = load_features(conn, config)
    position = {image_id: i for i, image_id in enumerate(features.ids.tolist())}
    # Оценки исключённых из выдачи и ещё не размеченных картинок не используются.
    rated = sorted((position[i], v) for i, v in ratings(conn).items() if i in position)
    result = CalibrationResult(count=len(rated), required=config.difficulty.min_ratings)
    if not result.enough:
        return result
    rows = np.array([row for row, _ in rated])
    y = np.array([value for _, value in rated], dtype=np.float64)
    names, matrix = feature_matrix(features)
    x = matrix[rows]
    start = compute_scores(config.difficulty, features).total
    result.before = spearman(start[rows], y)
    result.after = spearman(held_out_predictions(x, y), y)
    result.alpha = choose_alpha(x, y)
    weights, result.intercept = ridge_fit(x, y, result.alpha)
    result.weights = dict(zip(names, map(float, weights), strict=True))
    if result.improved and not dry_run:
        result.saved = _save(config, result)
    return result


def _save(config: Config, result: CalibrationResult) -> str:
    """Текущие веса и копия с датой: прежние калибровки не пропадают."""
    created = utcnow()
    data = {
        "format": WEIGHTS_FORMAT,
        "created_at": created,
        "ratings": result.count,
        "alpha": result.alpha,
        "spearman_before": result.before,
        "spearman_after": result.after,
        "intercept": result.intercept,
        "features": result.weights,
    }
    text = json.dumps(data, ensure_ascii=False, indent=2)
    stamp = created.replace(":", "").replace("+0000", "Z")
    history = config.weights_path.with_name(f"difficulty_weights_{stamp}.json")
    history.write_text(text, encoding="utf-8")
    temporary = config.weights_path.with_suffix(".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(config.weights_path)
    return config.weights_path.as_posix()


def suggest(conn: sqlite3.Connection, count: int) -> list[Row]:
    """Картинки для оценки: по очереди из всех уровней, непохожие на уже выбранные.

    Приоритет у тех, где три оценки сильно расходятся: там общий балл сильнее
    всего зависит от весов, и оценка пользователя даёт больше пользы.
    """
    rows = scored_rows(conn)
    rated = ratings(conn)
    points = {r.image_id: np.array([getattr(r, a) for a in AXES]) / 100 for r in rows}
    taken = [points[i] for i in rated if i in points]
    rng = np.random.default_rng(len(rated))  # после новых оценок подборка меняется
    pools = []
    for level in range(1, 6):
        found = [r for r in rows if r.level == level and r.image_id not in rated]
        order = rng.permutation(len(found))[:SUGGEST_POOL]
        pools.append([found[i] for i in order])
    chosen: list[Row] = []
    while len(chosen) < count and any(pools):
        for pool in pools:
            if pool and len(chosen) < count:
                best = _most_useful(pool, points, taken)
                taken.append(points[pool[best].image_id])
                chosen.append(pool.pop(best))
    return chosen


def _most_useful(pool: list[Row], points: dict[int, np.ndarray], taken: list[np.ndarray]) -> int:
    matrix = np.array([points[r.image_id] for r in pool])
    spread = matrix.std(axis=1)
    if not taken:
        return int(np.argmax(spread))
    distance = np.linalg.norm(matrix[:, None, :] - np.array(taken)[None, :, :], axis=2).min(axis=1)
    return int(np.argmax(distance * (1 + 2 * spread)))
