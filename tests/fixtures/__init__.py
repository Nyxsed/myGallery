"""Тестовые картинки генерируются кодом: настоящая коллекция в тестах не используется."""

from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw


def sketch(size=(400, 300)) -> Image.Image:
    """Монохромный скетч: несколько чёрных линий на белом."""
    image = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(image)
    draw.ellipse((80, 40, 260, 220), outline="black", width=3)
    draw.line((20, 280, 380, 200), fill="black", width=3)
    return image


def flat(size=(400, 300)) -> Image.Image:
    """Плоская заливка четырьмя цветами."""
    image = Image.new("RGB", size, (250, 220, 200))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 200, 400, 300), fill=(60, 120, 200))
    draw.ellipse((120, 50, 280, 210), fill=(240, 90, 90))
    draw.polygon([(200, 0), (260, 90), (140, 90)], fill=(40, 40, 40))
    return image


def noisy(size=(400, 300), seed=1) -> Image.Image:
    """Шумная «детальная» картинка."""
    pixels = np.random.default_rng(seed).integers(0, 256, (size[1], size[0], 3), dtype=np.uint8)
    return Image.fromarray(pixels)


def gradient(size=(400, 300)) -> Image.Image:
    """Плавный серый градиент: аналог мягкой растушёвки."""
    row = np.linspace(0, 255, size[0]).astype(np.uint8)
    return Image.fromarray(np.tile(row, (size[1], 1))).convert("RGB")


def comic_page(size=(600, 800)) -> Image.Image:
    """«Манга-страница»: шесть прямоугольных рамок."""
    image = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(image)
    for top in (30, 290, 550):
        for left in (30, 315):
            draw.rectangle((left, top, left + 255, top + 220), outline="black", width=4)
    return image


def transparent(size=(200, 200)) -> Image.Image:
    """Прозрачный фон (под ним чёрный цвет) и красный квадрат в центре."""
    image = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(image).rectangle((50, 50, 150, 150), fill=(255, 0, 0, 255))
    return image


def save(image: Image.Image, path: Path, **options) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, **options)
    return path


def broken(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"this is not an image")
    return path


def make_collection(root: Path) -> None:
    save(sketch(), root / "sketch.png")
    save(flat(), root / "flat.png")
    save(noisy(), root / "sub" / "noisy.jpg", quality=95)
    save(transparent(), root / "transparent.png")
    save(noisy(seed=2), root / "Картинка с пробелом.png")
    broken(root / "broken.jpg")
