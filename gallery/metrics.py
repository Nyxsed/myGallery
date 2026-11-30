"""Пиксельные метрики для оценки сложности рисования.

Все функции чистые и принимают RGB-массив uint8 (H, W, 3) после `normalize`.
Изменил формулу, порог или набор метрик — подними версию этапа metrics в stages.py.
"""

from collections.abc import Callable

import cv2
import numpy as np
from PIL import Image

LONG_SIDE = 768
PALETTE_SIDE = 256

GRAY_CHROMA = 8.0  # |a|, |b| в Lab ниже этого — пиксель без цвета
PALETTE_K = 16
PALETTE_MERGE_DISTANCE = 10.0  # ΔE: более близкие кластеры считаются одним цветом
PALETTE_MIN_SHARE = 0.01

CANNY_UPPER_RANGE = (60.0, 150.0)
MIN_CONTOUR_LENGTH = 20.0
SMOOTH_GRADIENT = (1.5, 10.0)  # уровней яркости на пиксель
HF_SIGMA = 2.0

BACKGROUND_TOLERANCE = 16  # наибольшее отличие по каналу от цвета фона

FRAME_MIN_LENGTH = 0.25  # доля длинной стороны
FRAME_MAX_ANGLE = 2.0  # градусы от горизонтали или вертикали
FRAME_MERGE_PX = 8
FRAME_EDGE_PX = 3  # линии у самого края кадра не считаются
COMIC_MIN_LINES = 6
COMIC_MIN_PER_AXIS = 2


def normalize(image: Image.Image) -> np.ndarray:
    """RGB-картинка → массив с длинной стороной LONG_SIDE (мелкие увеличиваются)."""
    return _resize(np.asarray(image.convert("RGB")), LONG_SIDE)


def _resize(img: np.ndarray, long_side: int) -> np.ndarray:
    height, width = img.shape[:2]
    scale = long_side / max(height, width)
    if scale == 1:
        return img
    # Минимум 2 пикселя: иначе у очень узкой картинки не посчитать градиент.
    size = (max(2, round(width * scale)), max(2, round(height * scale)))
    method = cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC
    return cv2.resize(img, size, interpolation=method)


def _gray(img: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)


def _lab(img: np.ndarray) -> np.ndarray:
    """Lab в обычных единицах: L 0..100, a и b около -127..127."""
    return cv2.cvtColor(img.astype(np.float32) / 255, cv2.COLOR_RGB2Lab)


def _entropy(shares: np.ndarray) -> float:
    shares = shares[shares > 0]
    return float(abs(-(shares * np.log2(shares)).sum()))


# --- цвет ---


def colorfulness(img: np.ndarray) -> float:
    """Hasler–Süsstrunk."""
    red, green, blue = (img[..., i].astype(np.float64) for i in range(3))
    rg = red - green
    yb = (red + green) / 2 - blue
    spread = np.hypot(rg.std(), yb.std())
    return float(spread + 0.3 * np.hypot(rg.mean(), yb.mean()))


def _saturation(img: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(img, cv2.COLOR_RGB2HSV)[..., 1] / 255


def sat_mean(img: np.ndarray) -> float:
    return float(_saturation(img).mean())


def sat_p90(img: np.ndarray) -> float:
    return float(np.percentile(_saturation(img), 90))


def is_grayscale(img: np.ndarray) -> float:
    """1, если у 99% пикселей почти нет хромы."""
    chroma = np.abs(_lab(img)[..., 1:]).max(axis=2)
    return float(np.percentile(chroma, 99) < GRAY_CHROMA)


def palette_shares(img: np.ndarray) -> np.ndarray:
    """Доли значимых цветов: k-means в Lab, затем слияние близких кластеров.

    Без слияния шум JPEG на плоской заливке распадался бы на много «цветов».
    """
    pixels = _lab(_resize(img, PALETTE_SIDE)).reshape(-1, 3)
    k = min(PALETTE_K, len(pixels))
    cv2.setRNGSeed(0)  # одинаковый результат при повторном расчёте
    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 10, 1.0)
    _, labels, centers = cv2.kmeans(pixels, k, None, criteria, 1, cv2.KMEANS_PP_CENTERS)
    counts = np.bincount(labels.ravel(), minlength=k)
    merged = _merge_close(centers, counts) / len(pixels)
    significant = merged[merged >= PALETTE_MIN_SHARE]
    return significant if significant.size else merged.max(keepdims=True)


def _merge_close(centers: np.ndarray, counts: np.ndarray) -> np.ndarray:
    """Кластеры от крупных к мелким присоединяются к ближайшему похожему."""
    kept: list[np.ndarray] = []
    totals: list[int] = []
    for index in np.argsort(-counts, kind="stable"):
        distances = [float(np.linalg.norm(centers[index] - other)) for other in kept]
        if distances and min(distances) < PALETTE_MERGE_DISTANCE:
            totals[int(np.argmin(distances))] += int(counts[index])
        else:
            kept.append(centers[index])
            totals.append(int(counts[index]))
    return np.array(totals, dtype=np.float64)


def n_colors(img: np.ndarray) -> float:
    return float(len(palette_shares(img)))


def _palette_entropy_of(shares: np.ndarray) -> float:
    return _entropy(shares / shares.sum())


def palette_entropy(img: np.ndarray) -> float:
    return _palette_entropy_of(palette_shares(img))


# --- линии и детали ---


def canny_edges(img: np.ndarray) -> np.ndarray:
    """Canny с порогами от медианы яркости.

    Верхний порог ограничен: иначе на белом листе пропадают бледные карандашные
    линии, а на тёмной картинке краями становится шум.
    """
    gray = cv2.GaussianBlur(_gray(img), (3, 3), 0)
    upper = float(np.clip(1.33 * np.median(gray), *CANNY_UPPER_RANGE))
    return cv2.Canny(gray, upper / 2, upper)


def skeletonize(edges: np.ndarray) -> np.ndarray:
    """Утолщение на 1 px склеивает две кромки одной линии, затем скелет в 1 px."""
    thick = cv2.dilate(edges, np.ones((3, 3), np.uint8))
    if hasattr(cv2, "ximgproc"):
        return cv2.ximgproc.thinning(thick)
    return morphological_skeleton(thick)


def morphological_skeleton(binary: np.ndarray) -> np.ndarray:
    """Запасной вариант без opencv-contrib."""
    kernel = cv2.getStructuringElement(cv2.MORPH_CROSS, (3, 3))
    skeleton = np.zeros_like(binary)
    while cv2.countNonZero(binary):
        eroded = cv2.erode(binary, kernel, borderType=cv2.BORDER_CONSTANT, borderValue=0)
        skeleton |= cv2.subtract(binary, cv2.dilate(eroded, kernel))
        binary = eroded
    return skeleton


def _edge_density_of(edges: np.ndarray) -> float:
    return float(np.count_nonzero(edges) / edges.size)


def edge_density(img: np.ndarray) -> float:
    return _edge_density_of(canny_edges(img))


def _line_length_of(skeleton: np.ndarray) -> float:
    return float(np.count_nonzero(skeleton) / np.hypot(*skeleton.shape))


def line_length(img: np.ndarray) -> float:
    """Длина скелета контуров в диагоналях кадра."""
    return _line_length_of(skeletonize(canny_edges(img)))


def _n_contours_of(skeleton: np.ndarray) -> float:
    contours, _ = cv2.findContours(skeleton, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    return float(sum(cv2.arcLength(c, False) >= MIN_CONTOUR_LENGTH for c in contours))


def n_contours(img: np.ndarray) -> float:
    return _n_contours_of(skeletonize(canny_edges(img)))


def laplacian_var(img: np.ndarray) -> float:
    return float(cv2.Laplacian(_gray(img), cv2.CV_64F).var())


def gray_entropy(img: np.ndarray) -> float:
    """Энтропия гистограммы яркости, биты (0..8)."""
    gray = _gray(img)
    return _entropy(np.bincount(gray.ravel(), minlength=256) / gray.size)


def hf_energy(img: np.ndarray) -> float:
    """Доля вариации яркости, пропадающая после размытия (0..1)."""
    gray = _gray(img).astype(np.float32)
    total = float(((gray - gray.mean()) ** 2).sum())
    if total < 1e-6:
        return 0.0
    detail = gray - cv2.GaussianBlur(gray, (0, 0), HF_SIGMA)
    return float(min(1.0, (detail**2).sum() / total))


def gradient_smoothness(img: np.ndarray) -> float:
    """Доля пикселей со слабым, но заметным перепадом яркости: растушёвка, градиенты."""
    dy, dx = np.gradient(_gray(img).astype(np.float32))
    magnitude = np.hypot(dx, dy)
    low, high = SMOOTH_GRADIENT
    return float(((magnitude > low) & (magnitude < high)).mean())


# --- композиция ---


def background_mask(img: np.ndarray) -> np.ndarray:
    """Пиксели преобладающего у краёв цвета, связанные с краем кадра.

    Допуск считается от одного цвета, а не от соседа: заливка не «утекает» по градиенту.
    """
    border = np.concatenate([img[0], img[-1], img[1:-1, 0], img[1:-1, -1]])
    bins = (border >> 5).astype(np.int32) @ np.array([64, 8, 1])
    dominant = border[bins == np.bincount(bins).argmax()].mean(axis=0)
    close = np.abs(img.astype(np.float32) - dominant).max(axis=2) <= BACKGROUND_TOLERANCE
    _, labels = cv2.connectedComponents(close.astype(np.uint8), connectivity=8)
    touching = np.unique(np.concatenate([labels[0], labels[-1], labels[:, 0], labels[:, -1]]))
    return close & np.isin(labels, touching[touching != 0])


def _bg_fraction_of(mask: np.ndarray) -> float:
    return float(mask.mean())


def bg_fraction(img: np.ndarray) -> float:
    return _bg_fraction_of(background_mask(img))


def _bg_uniformity_of(img: np.ndarray, mask: np.ndarray) -> float:
    if not mask.any():
        return 0.0
    spread = float(img[mask].std(axis=0, dtype=np.float64).mean())
    return float(max(0.0, 1.0 - spread / (BACKGROUND_TOLERANCE / 2)))


def bg_uniformity(img: np.ndarray) -> float:
    """1 — фон одного цвета, ближе к 0 — пёстрый; 0, если фона нет."""
    return _bg_uniformity_of(img, background_mask(img))


def aspect(img: np.ndarray) -> float:
    """Ширина / высота."""
    return float(img.shape[1] / img.shape[0])


def megapixels(width: int, height: int) -> float:
    """По размерам оригинала: после normalize масштаб у всех одинаковый."""
    return width * height / 1_000_000


# --- манга-страницы и скриншоты ---


def _frame_axes(edges: np.ndarray) -> tuple[int, int]:
    """Сколько разных длинных горизонтальных и вертикальных линий на картинке."""
    height, width = edges.shape
    found = cv2.HoughLinesP(
        edges,
        1,
        np.pi / 180,
        threshold=80,
        minLineLength=FRAME_MIN_LENGTH * max(height, width),
        maxLineGap=3,
    )
    if found is None:
        return 0, 0
    horizontal, vertical = _split_by_axis(found.reshape(-1, 4))
    return _count_positions(horizontal, height), _count_positions(vertical, width)


def _split_by_axis(segments: np.ndarray) -> tuple[list[float], list[float]]:
    """Положения горизонтальных (y) и вертикальных (x) отрезков; наклонные отброшены."""
    horizontal, vertical = [], []
    for x1, y1, x2, y2 in segments.astype(float):
        angle = np.degrees(np.arctan2(abs(y2 - y1), abs(x2 - x1)))
        if angle <= FRAME_MAX_ANGLE:
            horizontal.append((y1 + y2) / 2)
        elif angle >= 90 - FRAME_MAX_ANGLE:
            vertical.append((x1 + x2) / 2)
    return horizontal, vertical


def _count_positions(positions: list[float], limit: int) -> int:
    """Близкие отрезки (две кромки одной рамки, разрывы) считаются одной линией."""
    count, previous = 0, -np.inf
    for position in sorted(positions):
        if not FRAME_EDGE_PX <= position <= limit - 1 - FRAME_EDGE_PX:
            continue
        if position - previous > FRAME_MERGE_PX:
            count += 1
        previous = position
    return count


def frame_lines(img: np.ndarray) -> float:
    """Число длинных горизонтальных и вертикальных линий."""
    return float(sum(_frame_axes(canny_edges(img))))


def _likely_comic_of(horizontal: int, vertical: int) -> float:
    enough = horizontal + vertical >= COMIC_MIN_LINES
    return float(enough and min(horizontal, vertical) >= COMIC_MIN_PER_AXIS)


def likely_comic(img: np.ndarray) -> float:
    """Эвристика «вероятно манга-страница или скриншот»: много прямых в обе стороны. 0 или 1."""
    return _likely_comic_of(*_frame_axes(canny_edges(img)))


# --- всё вместе ---


def compute_all(img: np.ndarray, width: int, height: int) -> dict[str, float]:
    """Все метрики; общие промежуточные расчёты (палитра, края, фон) делаются один раз.

    width и height — размеры оригинала.
    """
    shares = palette_shares(img)
    edges = canny_edges(img)
    skeleton = skeletonize(edges)
    background = background_mask(img)
    horizontal, vertical = _frame_axes(edges)
    simple: tuple[Callable[[np.ndarray], float], ...] = (
        colorfulness,
        sat_mean,
        sat_p90,
        is_grayscale,
        laplacian_var,
        gray_entropy,
        hf_energy,
        gradient_smoothness,
    )
    values = {metric.__name__: metric(img) for metric in simple}
    values |= {
        "n_colors": float(len(shares)),
        "palette_entropy": _palette_entropy_of(shares),
        "edge_density": _edge_density_of(edges),
        "line_length": _line_length_of(skeleton),
        "n_contours": _n_contours_of(skeleton),
        "bg_fraction": _bg_fraction_of(background),
        "bg_uniformity": _bg_uniformity_of(img, background),
        "aspect": width / height,
        "megapixels": megapixels(width, height),
        "frame_lines": float(horizontal + vertical),
        "likely_comic": _likely_comic_of(horizontal, vertical),
    }
    return values
