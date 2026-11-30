import numpy as np
import pytest
from PIL import Image

from gallery import metrics as m
from tests import fixtures as fx


@pytest.fixture(scope="module")
def images() -> dict[str, np.ndarray]:
    return {
        name: m.normalize(getattr(fx, name)())
        for name in ("sketch", "flat", "noisy", "gradient", "comic_page")
    }


def solid(color: tuple[int, int, int]) -> np.ndarray:
    return m.normalize(Image.new("RGB", (300, 200), color))


@pytest.mark.parametrize(("size", "shape"), [((1600, 800), (384, 768)), ((100, 200), (768, 384))])
def test_normalize_scales_long_side(size, shape):
    assert m.normalize(Image.new("RGB", size)).shape[:2] == shape


def test_extremely_narrow_image_is_measurable():
    values = m.compute_all(m.normalize(Image.new("RGB", (4000, 2), "white")), 4000, 2)
    assert all(np.isfinite(v) for v in values.values())


def test_colorfulness_and_saturation(images):
    for metric in (m.colorfulness, m.sat_mean, m.sat_p90):
        assert metric(images["sketch"]) == pytest.approx(0, abs=1e-3)
        assert metric(images["flat"]) > 0
    assert m.sat_p90(solid((255, 0, 0))) == pytest.approx(1)
    assert m.sat_mean(solid((255, 0, 0))) == pytest.approx(1)
    assert m.colorfulness(images["noisy"]) > m.colorfulness(solid((128, 128, 128)))


def test_is_grayscale(images):
    assert m.is_grayscale(images["sketch"]) == 1
    assert m.is_grayscale(images["gradient"]) == 1
    assert m.is_grayscale(images["flat"]) == 0
    assert m.is_grayscale(images["noisy"]) == 0


def test_palette(images):
    assert m.n_colors(solid((10, 200, 30))) == 1
    assert m.palette_entropy(solid((10, 200, 30))) == 0
    assert m.n_colors(images["flat"]) == 4
    assert m.n_colors(images["flat"]) < m.n_colors(images["noisy"])
    assert m.palette_entropy(images["flat"]) < m.palette_entropy(images["noisy"])


def test_jpeg_noise_does_not_split_flat_colors(tmp_path):
    path = fx.save(fx.flat(), tmp_path / "flat.jpg", quality=60)
    with Image.open(path) as image:
        assert m.n_colors(m.normalize(image)) <= 5


def test_palette_is_deterministic(images):
    first = m.palette_shares(images["noisy"])
    assert np.array_equal(first, m.palette_shares(images["noisy"]))


@pytest.mark.parametrize(
    "metric", [m.edge_density, m.line_length, m.n_contours, m.laplacian_var, m.hf_energy]
)
def test_line_metrics_grow_with_detail(images, metric):
    assert metric(solid((255, 255, 255))) == 0
    assert metric(images["sketch"]) > 0
    assert metric(images["sketch"]) < metric(images["noisy"])


def test_line_length_counts_a_thick_line_once():
    image = np.full((768, 768, 3), 255, np.uint8)
    image[380:383, 100:668] = 0
    assert m.line_length(image) == pytest.approx(568 / np.hypot(768, 768), rel=0.05)


def test_pale_pencil_line_is_detected():
    image = np.full((768, 768, 3), 240, np.uint8)
    image[380:383, 100:668] = 190
    assert m.line_length(image) > 0.3


def test_morphological_skeleton_fallback():
    binary = np.zeros((40, 100), np.uint8)
    binary[15:22, 10:90] = 255
    skeleton = m.morphological_skeleton(binary)
    assert 0 < np.count_nonzero(skeleton) < np.count_nonzero(binary) / 3


def test_gray_entropy(images):
    assert m.gray_entropy(solid((90, 90, 90))) == 0
    assert m.gray_entropy(images["sketch"]) < m.gray_entropy(images["gradient"])


def test_gradient_smoothness(images):
    # Пила с шагом 2,5 уровня на пиксель — заведомо «мягкий» перепад.
    soft = np.tile((np.arange(768) % 96 * 2.5).astype(np.uint8), (200, 1))
    soft = np.dstack([soft] * 3)
    assert m.gradient_smoothness(soft) > 0.9
    assert m.gradient_smoothness(images["flat"]) < 0.05
    assert m.gradient_smoothness(images["sketch"]) < 0.05


def test_background(images):
    white = solid((255, 255, 255))
    assert m.bg_fraction(white) == 1
    assert m.bg_uniformity(white) == 1
    assert m.bg_fraction(images["sketch"]) > 0.7
    assert m.bg_fraction(images["noisy"]) < 0.1


def test_background_ignores_enclosed_areas():
    image = np.full((100, 100, 3), 255, np.uint8)
    image[20:80, 20:80] = 0
    image[30:70, 30:70] = 255  # белое внутри чёрной рамки фоном не считается
    assert m.bg_fraction(image) == pytest.approx(1 - 0.36)


def test_aspect_and_megapixels(images):
    assert m.aspect(images["sketch"]) == pytest.approx(4 / 3, rel=0.01)
    assert m.megapixels(2000, 1500) == 3


def test_comic_heuristic(images):
    assert m.frame_lines(images["comic_page"]) >= m.COMIC_MIN_LINES
    assert m.likely_comic(images["comic_page"]) == 1
    for name in ("sketch", "flat", "noisy"):
        assert m.likely_comic(images[name]) == 0


def test_compute_all_matches_single_functions(images):
    image = images["flat"]
    values = m.compute_all(image, 400, 300)
    assert len(values) == 19
    assert values["megapixels"] == pytest.approx(0.12)
    assert values["aspect"] == pytest.approx(4 / 3)
    for name, value in values.items():
        if name not in ("aspect", "megapixels"):
            assert value == pytest.approx(getattr(m, name)(image)), name
