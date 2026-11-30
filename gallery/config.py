"""Загрузка и проверка config.toml."""

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_EXTENSIONS = [".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif"]
DEFAULT_PROVIDERS = ["CUDAExecutionProvider", "DmlExecutionProvider", "CPUExecutionProvider"]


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
