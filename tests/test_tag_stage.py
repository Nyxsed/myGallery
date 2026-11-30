"""Этап tag на подставной модели: настоящая нейросеть и onnxruntime в тестах не нужны."""

import dataclasses

import numpy as np
import pytest
from PIL import Image

from gallery import stages
from gallery.config import ConfigError
from gallery.db import utcnow
from gallery.scan import scan
from gallery.tag_stage import BatchRunner, drop_model, plan_drop_model, run_tag
from gallery.tagger import Label, OnnxTagger, load_labels, preprocess
from tests.fixtures import transparent

MODEL = "wd-eva02-large-v3"
OTHER = "wd-swinv2-v3"
LABELS = [Label("general", "rating"), Label("1girl", "general"), Label("rare", "general")]


class FakeTagger:
    labels = LABELS
    size = 32
    provider = "FakeProvider"

    def __init__(self, max_batch: int = 1000) -> None:
        self.max_batch = max_batch
        self.batches: list[tuple[int, ...]] = []

    def predict(self, batch: np.ndarray) -> np.ndarray:
        if len(batch) > self.max_batch:
            raise RuntimeError("CUDA error: out of memory")
        self.batches.append(batch.shape)
        assert batch.dtype == np.float32
        return np.tile(np.array([0.9, 0.5, 0.01], dtype=np.float32), (len(batch), 1))


@pytest.fixture
def scanned(conn, config):
    scan(conn, config)
    return conn


def count(conn, table: str) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_preprocess_shape_type_and_channels():
    image = Image.new("RGB", (40, 20), (255, 0, 0))
    pixels = preprocess(image, 64)
    assert pixels.shape == (64, 64, 3)
    assert pixels.dtype == np.float32
    assert pixels[32, 32].tolist() == [0.0, 0.0, 255.0]  # BGR
    assert pixels[0, 0].tolist() == [255.0, 255.0, 255.0]  # белые поля
    assert pixels.max() == 255.0  # диапазон 0–255, без нормировки


def test_preprocess_keeps_size_without_padding():
    pixels = preprocess(transparent((48, 48)).convert("RGB"), 48)
    assert pixels.shape == (48, 48, 3)


def test_load_labels(tmp_path):
    path = tmp_path / "selected_tags.csv"
    path.write_text(
        "tag_id,name,category,count\n1,general,9,1\n2,long_hair,0,1\n3,some_hero,4,1\n",
        encoding="utf-8",
    )
    assert load_labels(path) == [
        Label("general", "rating"),
        Label("long_hair", "general"),
        Label("some_hero", "character"),
    ]


def test_missing_model_is_explained(tmp_path):
    with pytest.raises(ConfigError, match="models download"):
        OnnxTagger(tmp_path, MODEL, ["CPUExecutionProvider"])


def test_run_stores_tags_and_is_idempotent(scanned, config):
    fake = FakeTagger()
    summary = run_tag(scanned, config, tagger=fake)
    assert (summary.tagged, summary.errors, summary.provider) == (5, 0, "FakeProvider")
    assert all(shape[1:] == (32, 32, 3) for shape in fake.batches)
    assert count(scanned, "auto_tags") == 10  # score 0.01 ниже store_min_score
    assert count(scanned, "tags") == 2

    again = run_tag(scanned, config, tagger=FakeTagger(max_batch=0))
    assert (again.tagged, again.skipped) == (0, 5)


def test_limit_and_force(scanned, config):
    assert run_tag(scanned, config, limit=2, tagger=FakeTagger()).tagged == 2
    assert run_tag(scanned, config, tagger=FakeTagger()).tagged == 3
    assert run_tag(scanned, config, limit=1, force=True, tagger=FakeTagger()).tagged == 1
    assert count(scanned, "auto_tags") == 10


def test_other_model_is_separate_and_force_keeps_it(scanned, config):
    run_tag(scanned, config, tagger=FakeTagger())
    assert run_tag(scanned, config, model=OTHER, tagger=FakeTagger()).tagged == 5
    assert count(scanned, "auto_tags") == 20
    run_tag(scanned, config, model=OTHER, force=True, tagger=FakeTagger())
    assert not list(stages.pending(scanned, "tag", stages.version_of("tag", MODEL)))


def test_drop_model_keeps_manual_data(scanned, config):
    run_tag(scanned, config, tagger=FakeTagger())
    run_tag(scanned, config, model=OTHER, tagger=FakeTagger())
    image_id, tag_id = scanned.execute("SELECT image_id, tag_id FROM auto_tags").fetchone()
    for table in ("manual_tags", "manual_tag_blocks"):
        scanned.execute(f"INSERT INTO {table} VALUES (?, ?, ?)", (image_id, tag_id, utcnow()))

    plan = plan_drop_model(scanned, MODEL)
    assert (plan.tags, plan.images, plan.runs) == (10, 5, 5)
    assert count(scanned, "auto_tags") == 20  # план ничего не меняет

    drop_model(scanned, MODEL)
    assert count(scanned, "auto_tags") == 10
    assert count(scanned, "manual_tags") == count(scanned, "manual_tag_blocks") == 1
    assert len(list(stages.pending(scanned, "tag", stages.version_of("tag", MODEL)))) == 5
    assert not list(stages.pending(scanned, "tag", stages.version_of("tag", OTHER)))


def test_out_of_memory_shrinks_batch(scanned, config):
    summary = run_tag(scanned, config, tagger=FakeTagger(max_batch=2))
    assert (summary.tagged, summary.batch_size) == (5, 2)


def test_other_inference_errors_do_not_mark_images(scanned, config):
    class Broken(FakeTagger):
        def predict(self, batch):
            raise RuntimeError("driver crashed")

    with pytest.raises(RuntimeError, match="driver crashed"):
        run_tag(scanned, config, tagger=Broken())
    assert count(scanned, "stage_runs") == 0


def test_out_of_memory_on_single_image_is_raised():
    runner = BatchRunner(FakeTagger(max_batch=0), 4)
    with pytest.raises(RuntimeError, match="out of memory"):
        runner.run([np.zeros((32, 32, 3), np.float32)] * 3)


def test_bad_and_vanished_files(scanned, config, root):
    (root / "flat.png").write_bytes(b"broken after scan")
    (root / "sketch.png").unlink()
    summary = run_tag(scanned, config, tagger=FakeTagger())
    assert (summary.tagged, summary.errors) == (3, 2)
    # Битый файл отмечен ошибкой, пропавший остаётся в очереди.
    version = stages.version_of("tag", MODEL)
    assert len(list(stages.pending(scanned, "tag", version))) == 1
    again = run_tag(scanned, config, retry_errors=True, tagger=FakeTagger())
    assert (again.tagged, again.errors) == (0, 2)


def test_batches_do_not_exceed_config(scanned, config):
    small = dataclasses.replace(config, tagger=dataclasses.replace(config.tagger, batch_size=2))
    fake = FakeTagger()
    run_tag(scanned, small, tagger=fake)
    assert [shape[0] for shape in fake.batches] == [2, 2, 1]
