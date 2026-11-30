"""Формула сложности: чистые функции над массивами, без базы.

Три оценки («Линии», «Тон», «Сюжет») и общий балл. Пиксельные метрики берутся
перцентилями по коллекции, теги — вероятностями (0..1): у редкого тега почти все
значения нулевые, и перцентиль от них не имел бы смысла.

Изменил формулу — подними DIFFICULTY_VERSION в stages.py.
"""

from collections.abc import Mapping
from dataclasses import dataclass

import numpy as np

from gallery.config import AXES, DifficultyConfig

MIN_EFFECT = 0.003  # меньшие вклады в components не пишутся


@dataclass(frozen=True)
class Features:
    """Признаки всех картинок; столбец — массив той же длины, что и ids."""

    ids: np.ndarray
    columns: dict[str, np.ndarray]  # имя признака → значения 0..1


@dataclass(frozen=True)
class Scores:
    axes: dict[str, np.ndarray]  # «lines», «tone», «subject» → 0..100
    total: np.ndarray  # 0..100
    levels: np.ndarray  # 1..5
    components: list[dict[str, dict[str, float]]]


def percentiles(values: np.ndarray) -> np.ndarray:
    """Ранг в долях 0..1; равные значения получают общий средний ранг."""
    values = np.asarray(values, dtype=np.float64)
    if values.size == 0:
        return values
    _, inverse, counts = np.unique(values, return_inverse=True, return_counts=True)
    middle = np.cumsum(counts) - (counts + 1) / 2
    if values.size == 1:
        return np.array([0.5])
    return middle[inverse] / (values.size - 1)


def pixel_feature(name: str) -> str:
    return f"px:{name}"


def tag_feature(key: str) -> str:
    return f"tag:{key}"


def axis_terms(config: DifficultyConfig, axis: str) -> list[tuple[str, float]]:
    """Признаки одной оценки с их весами."""
    pixels = [(pixel_feature(n), w) for n, w in config.pixel_weights.get(axis, {}).items()]
    tags = [(tag_feature(k), w) for k, w in config.tag_weights.get(axis, {}).items()]
    return pixels + tags


def build_features(
    config: DifficultyConfig,
    ids: np.ndarray,
    metrics: Mapping[str, np.ndarray],
    tags: Mapping[str, Mapping[int, float]],
) -> Features:
    """metrics: имя → значения по ids; tags: тег → {image_id: вероятность}.

    Ключ вида «a|b|c» — группа тегов, берётся наибольшая из вероятностей.
    """
    columns: dict[str, np.ndarray] = {}
    for axis in AXES:
        for name in config.pixel_weights.get(axis, {}):
            columns[pixel_feature(name)] = percentiles(metrics[name])
        for key in config.tag_weights.get(axis, {}):
            found = [tags.get(name, {}) for name in key.split("|")]
            columns[tag_feature(key)] = np.array(
                [max(scores.get(int(i), 0.0) for scores in found) for i in ids], dtype=np.float64
            )
    return Features(ids, columns)


def contribution(values: np.ndarray, weight: float) -> np.ndarray:
    """Вклад признака; при отрицательном весе признак инвертируется."""
    return weight * values if weight >= 0 else -weight * (1 - values)


def level_of(scores: np.ndarray, thresholds: tuple[float, ...]) -> np.ndarray:
    """Уровень 1..5 по четырём порогам балла."""
    return np.searchsorted(np.array(thresholds), scores, side="right") + 1


def compute_scores(
    config: DifficultyConfig, features: Features, fitted: Mapping[str, float] | None = None
) -> Scores:
    """fitted — веса после калибровки; они заменяют только общий балл."""
    size = len(features.ids)
    axes: dict[str, np.ndarray] = {}
    for axis in AXES:
        raw = np.zeros(size)
        for name, weight in axis_terms(config, axis):
            raw += contribution(features.columns[name], weight)
        axes[axis] = percentiles(raw) * 100
    if fitted is None:
        raw_total = sum(config.axis_weights[a] * axes[a] / 100 for a in AXES)
        effects = _start_effects(config, features)
    else:
        raw_total = _fitted_total(features, fitted)
        effects = _fitted_effects(config, features, fitted)
    # Округление убирает различия порядка ошибки вычислений: равные картинки равны.
    total = percentiles(np.round(raw_total, 9)) * 100
    return Scores(axes, total, level_of(total, config.level_thresholds), _components(effects, size))


def _centered(values: np.ndarray) -> np.ndarray:
    return values - values.mean() if values.size else values


def _start_effects(config: DifficultyConfig, features: Features) -> dict[str, dict]:
    """Эффект признака: на сколько он делает картинку сложнее (+) или проще (−) средней."""
    return {
        axis: {
            name: _effect(features.columns[name], config.axis_weights[axis] * weight)
            for name, weight in axis_terms(config, axis)
        }
        for axis in AXES
    }


def _effect(column: np.ndarray, weight: float) -> tuple[np.ndarray, np.ndarray]:
    """(эффект на балл, отклонение признака от среднего)."""
    deviation = _centered(column)
    return weight * deviation, deviation


def _fitted_total(features: Features, fitted: Mapping[str, float]) -> np.ndarray:
    total = np.zeros(len(features.ids))
    for name, weight in fitted.items():
        if name in features.columns:
            total += weight * features.columns[name]
    return total


def _fitted_effects(
    config: DifficultyConfig, features: Features, fitted: Mapping[str, float]
) -> dict[str, dict]:
    return {
        axis: {
            name: _effect(features.columns[name], fitted.get(name, 0.0))
            for name, _ in axis_terms(config, axis)
        }
        for axis in AXES
    }


def _components(effects: dict[str, dict], size: int) -> list[dict[str, dict[str, float]]]:
    result: list[dict[str, dict[str, float]]] = [{a: {} for a in AXES} for _ in range(size)]
    for axis, columns in effects.items():
        for name, (values, deviation) in columns.items():
            for index in np.flatnonzero(np.abs(values) >= MIN_EFFECT):
                key = name
                if name.startswith("tag:") and deviation[index] < 0:
                    key = "no:" + name.removeprefix("tag:")  # эффект даёт отсутствие тега
                result[index][axis][key] = round(float(values[index]), 4)
    return result


def top_reasons(
    components: Mapping[str, Mapping[str, float]], level: int, count: int = 3
) -> list[tuple[str, float]]:
    """Самые весомые причины в сторону уровня: у простых — «−», у сложных — «+»."""
    flat = [(name, value) for part in components.values() for name, value in part.items()]
    if level <= 2:
        flat = [item for item in flat if item[1] < 0]
    elif level >= 4:
        flat = [item for item in flat if item[1] > 0]
    return sorted(flat, key=lambda item: (-abs(item[1]), item[0]))[:count]


_PIXEL_LABELS = {
    "line_length": "длина линий",
    "n_contours": "число контуров",
    "edge_density": "плотность краёв",
    "gradient_smoothness": "мягкие переходы тона",
    "gray_entropy": "разнообразие тонов",
}


def reason_text(name: str, effect: float) -> str:
    kind, _, key = name.partition(":")
    if kind == "px":
        label = _PIXEL_LABELS.get(key, key)
        return f"{label}: {'выше' if effect > 0 else 'ниже'} средней"
    first, *rest = key.split("|")
    label = f"тег {first}" + (" и похожие" if rest else "")
    if kind == "no":
        label = "нет: " + label
    return f"{'сложнее' if effect > 0 else 'проще'} — {label}"
