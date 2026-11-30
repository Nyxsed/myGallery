"""Чтение картинок через Pillow. Оригиналы открываются только на чтение."""

import warnings
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps

# Крупные арты — норма; всё, что вдвое больше лимита, Pillow отклонит как «бомбу».
Image.MAX_IMAGE_PIXELS = 200_000_000
warnings.simplefilter("ignore", Image.DecompressionBombWarning)

_EXIF_ORIENTATION = 0x0112
_ROTATED = {5, 6, 7, 8}


@dataclass(frozen=True)
class ImageInfo:
    width: int | None = None
    height: int | None = None
    format: str | None = None
    is_animated: bool = False
    error: str | None = None


def describe_error(error: Exception) -> str:
    return f"{type(error).__name__}: {error}"


def probe(path: str | Path) -> ImageInfo:
    """Размеры (с учётом EXIF-поворота) и формат по заголовку, без декодирования пикселей."""
    try:
        with Image.open(path) as image:
            width, height = image.size
            if image.getexif().get(_EXIF_ORIENTATION) in _ROTATED:
                width, height = height, width
            animated = bool(getattr(image, "is_animated", False))
            return ImageInfo(width, height, image.format, animated)
    except Exception as error:  # битый файл может бросить что угодно
        return ImageInfo(error=describe_error(error))


def load_rgb(path: str | Path, draft_size: int | None = None) -> Image.Image:
    """Первый кадр в RGB: EXIF-поворот, прозрачность на белом.

    draft_size позволяет декодировать крупный JPEG в уменьшенном виде (быстрее).
    """
    with Image.open(path) as image:
        if draft_size:
            image.draft("RGB", (draft_size, draft_size))
        image.load()
        return _to_rgb(ImageOps.exif_transpose(image))


def _to_rgb(image: Image.Image) -> Image.Image:
    if image.mode.startswith("I;16"):
        image = image.point(lambda value: value / 256, "L")
    if image.has_transparency_data:
        rgba = image.convert("RGBA")
        background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        return Image.alpha_composite(background, rgba).convert("RGB")
    return image.convert("RGB")
