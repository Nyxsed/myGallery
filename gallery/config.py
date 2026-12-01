"""Загрузка и проверка config.toml."""

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_EXTENSIONS = [".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif"]
DEFAULT_PROVIDERS = ["CUDAExecutionProvider", "DmlExecutionProvider", "CPUExecutionProvider"]

AXES = ("lines", "tone", "subject")  # «Линии», «Тон», «Сюжет»
PIXEL_METRICS = {
    "lines": ("line_length", "n_contours", "edge_density"),
    "tone": ("gradient_smoothness", "gray_entropy"),
}
DEFAULT_AXIS_WEIGHTS = {"lines": 0.4, "tone": 0.3, "subject": 0.3}
DEFAULT_PIXEL_WEIGHTS = {
    "lines": {"line_length": 0.45, "n_contours": 0.35, "edge_density": 0.2},
    "tone": {"gradient_smoothness": 0.7, "gray_entropy": 0.3},
}
# Ключ «a|b» — группа похожих тегов (берётся наибольшая вероятность).
_CHARACTERS_2 = (
    "multiple_girls|multiple_boys|2girls|2boys|3girls|3boys|4girls|4boys|5girls|5boys"
    "|6+girls|6+boys|multiple_others"
)
_CHARACTERS_3 = "3girls|3boys|4girls|4boys|5girls|5boys|6+girls|6+boys|crowd"
_HANDS = (
    "hand_up|hands_up|own_hands_together|own_hands_clasped|interlocked_fingers|v"
    "|spread_fingers|outstretched_hand|open_hand|holding_hands|heart_hands"
)
DEFAULT_TAG_WEIGHTS = {
    "lines": {"armor": 0.15, "mecha": 0.2, "lace": 0.15, "frills": 0.1},
    "tone": {"flat_color": -0.3, "lineart": -0.3, "sketch": -0.15, "monochrome|greyscale": -0.05},
    "subject": {
        "chibi": -0.8,
        "simple_background|white_background": -0.5,
        "no_humans": -0.4,
        "upper_body|portrait": -0.3,
        _CHARACTERS_2: 1.0,
        _CHARACTERS_3: 0.5,
        "scenery|outdoors|indoors": 0.6,
        _HANDS: 0.3,
        "holding_weapon|weapon": 0.4,
        "foreshortening|perspective": 0.6,
        "from_below|from_above|dutch_angle": 0.4,
        "full_body": 0.35,
        "armor": 0.4,
        "mecha": 0.6,
        "lace|frills": 0.2,
        "water": 0.2,
        "gradient_background": 0.05,
    },
}
# Метки вида картинки: не уровни шкалы, а отдельный признак.
DEFAULT_KIND_TAGS = {
    "photo": {"photorealistic": 0.35, "photo_(medium)": 0.35, "realistic": 0.7},
    "pixel_art": {"pixel_art": 0.35, "pixelated": 0.5},
}


class ConfigError(Exception):
    """Ошибка в конфиге с понятным пользователю текстом."""


@dataclass(frozen=True)
class TaggerConfig:
    model: str = "wd-eva02-large-v3"
    store_min_score: float = 0.05  # всё, что выше, пишется в базу
    default_threshold: float = 0.35  # порог показа общих тегов
    character_threshold: float = 0.85
    providers: tuple[str, ...] = tuple(DEFAULT_PROVIDERS)
    batch_size: int = 8


@dataclass(frozen=True)
class DifficultyConfig:
    axis_weights: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_AXIS_WEIGHTS))
    pixel_weights: dict[str, dict[str, float]] = field(
        default_factory=lambda: {a: dict(w) for a, w in DEFAULT_PIXEL_WEIGHTS.items()}
    )
    tag_weights: dict[str, dict[str, float]] = field(
        default_factory=lambda: {a: dict(w) for a, w in DEFAULT_TAG_WEIGHTS.items()}
    )
    kind_tags: dict[str, dict[str, float]] = field(
        default_factory=lambda: {k: dict(w) for k, w in DEFAULT_KIND_TAGS.items()}
    )
    level_thresholds: tuple[float, ...] = (20.0, 40.0, 60.0, 80.0)  # по умолчанию квинтили
    min_ratings: int = 60  # меньше оценок — калибровки нет


@dataclass(frozen=True)
class ServerConfig:
    host: str = "127.0.0.1"  # другой адрес не принимается
    port: int = 8765


@dataclass(frozen=True)
class Config:
    data_dir: Path
    models_dir: Path
    roots: tuple[str, ...]  # абсолютные пути с "/"
    extensions: frozenset[str]
    exclude_globs: tuple[str, ...]
    workers: int
    thumb_size: int
    thumb_quality: int
    tagger: TaggerConfig = TaggerConfig()
    difficulty: DifficultyConfig = field(default_factory=DifficultyConfig)
    server: ServerConfig = ServerConfig()
    source: Path | None = None  # файл, из которого прочитан конфиг

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def weights_path(self) -> Path:
        return self.data_dir / "difficulty_weights.json"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "gallery.sqlite"

    @property
    def thumbs_dir(self) -> Path:
        return self.data_dir / "thumbs"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"


def normalize_path(path: str | Path) -> str:
    """Абсолютный путь с "/" без завершающего слэша (кроме корня диска)."""
    result = Path(os.path.abspath(path)).as_posix()
    return result if result.endswith(":/") else result.rstrip("/")


def is_inside(path: str, parent: str) -> bool:
    """Лежит ли path внутри parent (или совпадает), без учёта регистра."""
    child, base = path.lower().rstrip("/") + "/", parent.lower().rstrip("/") + "/"
    return child.startswith(base)


def load_config(path: Path) -> Config:
    """Читает конфиг, проверяет значения и создаёт data_dir и models_dir."""
    raw = _read_toml(path)
    roots = tuple(normalize_path(r) for r in _str_list(raw, "roots", None))
    if not roots:
        raise ConfigError("roots: укажи хотя бы одну папку с картинками")
    _check_no_nested(roots)
    thumbs = raw.get("thumbs", {})
    config = Config(
        data_dir=Path(normalize_path(_required_str(raw, "data_dir"))),
        models_dir=Path(normalize_path(_required_str(raw, "models_dir"))),
        roots=roots,
        extensions=frozenset(
            "." + e.lower().lstrip(".") for e in _str_list(raw, "extensions", DEFAULT_EXTENSIONS)
        ),
        exclude_globs=tuple(_str_list(raw, "exclude_globs", [])),
        workers=_int_in_range(raw, "workers", 8, 1, 61),
        thumb_size=_int_in_range(thumbs, "size", 320, 32, 2048),
        thumb_quality=_int_in_range(thumbs, "quality", 80, 1, 100),
        tagger=_load_tagger(raw.get("tagger", {})),
        difficulty=_load_difficulty(raw.get("difficulty", {})),
        server=_load_server(raw.get("server", {})),
        source=path.resolve(),
    )
    _prepare_dirs(config)
    return config


def require_roots(roots: tuple[str, ...]) -> None:
    """Недоступный корень — ошибка: иначе скан счёл бы все его файлы пропавшими."""
    missing = [r for r in roots if not os.path.isdir(r)]
    if missing:
        raise ConfigError(
            "Папки с картинками недоступны (диск не подключён или путь неверный): "
            + ", ".join(missing)
        )


def _read_toml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ConfigError(
            f"Конфиг не найден: {path.resolve()}. Скопируй config.example.toml в config.toml."
        )
    try:
        return tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise ConfigError(f"Не удалось разобрать {path}: {error}") from error


def _required_str(raw: dict[str, Any], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{key}: нужна непустая строка с путём")
    return value


def _str_list(raw: dict[str, Any], key: str, default: list[str] | None) -> list[str]:
    value = raw.get(key, default)
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ConfigError(f"{key}: нужен список непустых строк")
    return value


def _int_in_range(raw: dict[str, Any], key: str, default: int, low: int, high: int) -> int:
    value = raw.get(key, default)
    if type(value) is not int or not low <= value <= high:
        raise ConfigError(f"{key}: нужно целое число от {low} до {high}")
    return value


def _load_tagger(raw: dict[str, Any]) -> TaggerConfig:
    defaults = TaggerConfig()
    model = raw.get("model", defaults.model)
    if not isinstance(model, str) or not model:
        raise ConfigError("tagger.model: нужно имя модели")
    config = TaggerConfig(
        model=model,
        store_min_score=_score(raw, "store_min_score", defaults.store_min_score),
        default_threshold=_score(raw, "default_threshold", defaults.default_threshold),
        character_threshold=_score(raw, "character_threshold", defaults.character_threshold),
        providers=tuple(_str_list(raw, "providers", DEFAULT_PROVIDERS)),
        batch_size=_int_in_range(raw, "batch_size", defaults.batch_size, 1, 256),
    )
    if config.store_min_score > min(config.default_threshold, config.character_threshold):
        raise ConfigError("tagger.store_min_score: не может быть выше порогов показа")
    return config


def _score(raw: dict[str, Any], key: str, default: float) -> float:
    value = raw.get(key, default)
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise ConfigError(f"tagger.{key}: нужно число от 0 до 1")
    return float(value)


def _load_server(raw: dict[str, Any]) -> ServerConfig:
    """Сервер не имеет входа по паролю, поэтому доступен только с этого компьютера."""
    defaults = ServerConfig()
    if raw.get("host", defaults.host) != defaults.host:
        raise ConfigError("server.host: поддерживается только 127.0.0.1")
    return ServerConfig(port=_int_in_range(raw, "port", defaults.port, 1, 65535))


def _load_difficulty(raw: dict[str, Any]) -> DifficultyConfig:
    """Таблица тегов из конфига заменяет таблицу по умолчанию целиком."""
    defaults = DifficultyConfig()
    axis_weights = _weights(raw, "axis_weights", defaults.axis_weights, AXES)
    if any(w < 0 for w in axis_weights.values()) or not any(axis_weights.values()):
        raise ConfigError("difficulty.axis_weights: веса не отрицательные и не все нули")
    pixel_raw = raw.get("pixel_weights", {})
    tag_raw = raw.get("tag_weights", {})
    kind_raw = raw.get("kind_tags", {})
    _check_keys(pixel_raw, "pixel_weights", tuple(PIXEL_METRICS))
    _check_keys(tag_raw, "tag_weights", AXES)
    _check_keys(kind_raw, "kind_tags", tuple(DEFAULT_KIND_TAGS))
    pixel_weights = {
        axis: _weights(pixel_raw, axis, defaults.pixel_weights[axis], PIXEL_METRICS[axis])
        for axis in PIXEL_METRICS
    }
    return DifficultyConfig(
        axis_weights=axis_weights,
        pixel_weights=pixel_weights,
        tag_weights={a: _weights(tag_raw, a, defaults.tag_weights[a]) for a in AXES},
        kind_tags={k: _weights(kind_raw, k, defaults.kind_tags[k]) for k in DEFAULT_KIND_TAGS},
        level_thresholds=_thresholds(raw, defaults.level_thresholds),
        min_ratings=_int_in_range(raw, "min_ratings", defaults.min_ratings, 10, 100_000),
    )


def _thresholds(raw: dict[str, Any], default: tuple[float, ...]) -> tuple[float, ...]:
    value = raw.get("level_thresholds", list(default))
    if not (
        isinstance(value, list)
        and len(value) == 4
        and all(type(t) in (int, float) and 0 <= t <= 100 for t in value)
        and value == sorted(value)
    ):
        raise ConfigError("difficulty.level_thresholds: нужно 4 числа от 0 до 100 по возрастанию")
    return tuple(float(t) for t in value)


def _check_keys(raw: Any, name: str, allowed: tuple[str, ...]) -> None:
    if not isinstance(raw, dict) or set(raw) - set(allowed):
        raise ConfigError(f"difficulty.{name}: допустимы только разделы {', '.join(allowed)}")


def _weights(
    raw: dict[str, Any],
    key: str,
    default: dict[str, float],
    allowed: tuple[str, ...] | None = None,
) -> dict[str, float]:
    """С allowed таблицу можно задать частично: остальное берётся по умолчанию."""
    value = raw.get(key, default)
    if not isinstance(value, dict) or not all(type(v) in (int, float) for v in value.values()):
        raise ConfigError(f"difficulty.{key}: нужна таблица «имя = число»")
    if allowed and set(value) - set(allowed):
        raise ConfigError(f"difficulty.{key}: допустимы только {', '.join(allowed)}")
    result = {name: float(weight) for name, weight in value.items()}
    return {**default, **result} if allowed else result


def _check_no_nested(roots: tuple[str, ...]) -> None:
    for i, first in enumerate(roots):
        for second in roots[i + 1 :]:
            if is_inside(first, second) or is_inside(second, first):
                raise ConfigError(f"roots: папки вложены друг в друга: {first} и {second}")


def _prepare_dirs(config: Config) -> None:
    """Каталоги приложения не должны попадать в коллекцию: она только для чтения."""
    for name, directory in (("data_dir", config.data_dir), ("models_dir", config.models_dir)):
        posix = directory.as_posix()
        if any(is_inside(posix, root) or is_inside(root, posix) for root in config.roots):
            raise ConfigError(f"{name}: не должен пересекаться с папками картинок ({posix})")
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise ConfigError(f"{name}: не удалось создать {posix}: {error}") from error
