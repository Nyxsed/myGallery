"""Модели WD Tagger v3: реестр, скачивание, предобработка и инференс в ONNX Runtime.

onnxruntime и huggingface_hub — optional extras, поэтому импортируются внутри функций.
Предобработка повторяет официальный Space SmilingWolf/wd-tagger (app.py).
"""

import csv
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from gallery.config import ConfigError

MODEL_FILE = "model.onnx"
TAGS_FILE = "selected_tags.csv"
CATEGORIES = {0: "general", 4: "character", 9: "rating"}
INSTALL_HINT = "uv sync --extra gpu"


@dataclass(frozen=True)
class ModelSpec:
    repo: str
    revision: str  # фиксированный коммит: повторное скачивание даст те же файлы


# Имя модели попадает в auto_tags.model и в версию этапа: не переименовывай.
MODELS: dict[str, ModelSpec] = {
    "wd-eva02-large-v3": ModelSpec(
        "SmilingWolf/wd-eva02-large-tagger-v3", "b25b82a03f7282e41aa2f257a52c7583b710bd1c"
    ),
    "wd-swinv2-v3": ModelSpec(
        "SmilingWolf/wd-swinv2-tagger-v3", "627aef95638667ddcaa3ac8ae625e88ea5b02f51"
    ),
}


@dataclass(frozen=True)
class Label:
    name: str
    category: str


def model_spec(name: str) -> ModelSpec:
    if name not in MODELS:
        raise ConfigError(f"Неизвестная модель «{name}». Доступны: {', '.join(MODELS)}")
    return MODELS[name]


def model_dir(models_dir: Path, name: str) -> Path:
    return models_dir / name


def is_downloaded(models_dir: Path, name: str) -> bool:
    return all((model_dir(models_dir, name) / f).is_file() for f in (MODEL_FILE, TAGS_FILE))


def download(models_dir: Path, name: str) -> Path:
    """Скачивает модель в models_dir. Готовые файлы повторно не скачиваются."""
    spec = model_spec(name)
    # Кэш HuggingFace не должен попасть на C:. Задаётся до импорта библиотеки.
    os.environ.setdefault("HF_HOME", str(models_dir / ".hf"))
    try:
        from huggingface_hub import hf_hub_download
    except ImportError as error:
        raise ConfigError(f"Нет huggingface_hub. Установи: {INSTALL_HINT}") from error
    target = model_dir(models_dir, name)
    for filename in (TAGS_FILE, MODEL_FILE):
        hf_hub_download(spec.repo, filename, revision=spec.revision, local_dir=target)
    return target


def load_labels(path: Path) -> list[Label]:
    """Теги в порядке выходов модели."""
    with open(path, encoding="utf-8", newline="") as file:
        return [
            Label(row["name"], CATEGORIES.get(int(row["category"]), "general"))
            for row in csv.DictReader(file)
        ]


def preprocess(image: Image.Image, size: int) -> np.ndarray:
    """RGB-картинка -> массив (size, size, 3): float32, BGR, значения 0–255."""
    side = max(image.size)
    square = Image.new("RGB", (side, side), (255, 255, 255))
    square.paste(image, ((side - image.width) // 2, (side - image.height) // 2))
    if side != size:
        square = square.resize((size, size), Image.Resampling.BICUBIC)
    return np.asarray(square, dtype=np.float32)[:, :, ::-1].copy()


def is_out_of_memory(error: Exception) -> bool:
    """ONNX Runtime не даёт отдельного типа исключения: смотрим на текст."""
    text = str(error).lower()
    markers = ("out of memory", "failed to allocate", "not enough memory", "8007000e")
    return isinstance(error, MemoryError) or any(marker in text for marker in markers)


class OnnxTagger:
    """Загруженная модель: вход NHWC float32, выход — вероятности по каждому тегу."""

    def __init__(self, models_dir: Path, name: str, providers: Sequence[str]) -> None:
        model_spec(name)
        if not is_downloaded(models_dir, name):
            raise ConfigError(
                f"Модель {name} не скачана. Выполни: gallery models download --model {name}"
            )
        directory = model_dir(models_dir, name)
        self.labels = load_labels(directory / TAGS_FILE)
        self._session = _create_session(directory / MODEL_FILE, providers)
        self.provider: str = self._session.get_providers()[0]
        self._input = self._session.get_inputs()[0]
        self.size = int(self._input.shape[1])
        outputs = self._session.get_outputs()[0].shape[-1]
        if outputs != len(self.labels):
            raise ConfigError(f"{name}: тегов в csv {len(self.labels)}, выходов модели {outputs}")

    def predict(self, batch: np.ndarray) -> np.ndarray:
        return self._session.run(None, {self._input.name: batch})[0]


def _create_session(path: Path, providers: Sequence[str]) -> Any:
    try:
        import onnxruntime as ort
    except ImportError as error:
        raise ConfigError(f"Нет onnxruntime. Установи: {INSTALL_HINT}") from error
    available = ort.get_available_providers()
    chosen = [p for p in providers if p in available]
    if not chosen:
        raise ConfigError(f"Ни один провайдер из конфига недоступен. Есть: {', '.join(available)}")
    if "CUDAExecutionProvider" in chosen and hasattr(ort, "preload_dlls"):
        ort.preload_dlls()  # CUDA и cuDNN из pip-пакетов nvidia-*
    options = ort.SessionOptions()
    if "DmlExecutionProvider" in chosen:  # требования DirectML
        options.enable_mem_pattern = False
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    # Арена растёт ровно на запрошенное: на 8 ГБ VRAM это отодвигает OOM.
    settings = {"CUDAExecutionProvider": {"arena_extend_strategy": "kSameAsRequested"}}
    return ort.InferenceSession(
        str(path), sess_options=options, providers=[(p, settings.get(p, {})) for p in chosen]
    )
