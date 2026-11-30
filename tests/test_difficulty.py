import dataclasses
import json
import tomllib
from pathlib import Path

import numpy as np
import pytest

from gallery import calibrate, difficulty, difficulty_stage, stages
from gallery.cli import main
from gallery.config import ConfigError, DifficultyConfig, load_config
from gallery.scan import scan
from tests.conftest import write_config
from tests.test_query import auto, manual
from tools.difficulty_ladder import build_page

CONFIG = DifficultyConfig()
PIXELS = [name for group in CONFIG.pixel_weights.values() for name in group]


def test_percentiles_ties_and_outliers():
    assert difficulty.percentiles(np.array([10.0, 30.0, 20.0])).tolist() == [0.0, 1.0, 0.5]
    assert difficulty.percentiles(np.array([1.0, 1.0, 2.0])).tolist() == [0.25, 0.25, 1.0]
    # Выброс не растягивает шкалу: важен только порядок.
    assert difficulty.percentiles(np.array([1.0, 2.0, 1e9])).tolist() == [0.0, 0.5, 1.0]
    assert difficulty.percentiles(np.array([7.0])).tolist() == [0.5]
    assert difficulty.percentiles(np.array([])).size == 0


def test_negative_weight_inverts():
    values = np.array([0.0, 0.25, 1.0])
    assert difficulty.contribution(values, 2).tolist() == [0.0, 0.5, 2.0]
    assert difficulty.contribution(values, -2).tolist() == [2.0, 1.5, 0.0]


def test_levels_follow_thresholds():
    scores = np.array([0.0, 19.9, 20.0, 59.0, 60.0, 80.0, 100.0])
    levels = difficulty.level_of(scores, CONFIG.level_thresholds)
    assert levels.tolist() == [1, 1, 2, 3, 4, 5, 5]


def synthetic(tags: dict) -> difficulty.Features:
    ids = np.arange(1, 6)
    ramp = np.arange(5, dtype=float)
    return difficulty.build_features(CONFIG, ids, {name: ramp for name in PIXELS}, tags)


def test_scores_axes_components_and_determinism():
    features = synthetic({"chibi": {1: 0.9}, "2girls": {5: 0.4}, "multiple_girls": {5: 0.8}})
    group = next(n for n in features.columns if n.startswith("tag:multiple_girls|"))
    assert features.columns[group].tolist() == [0, 0, 0, 0, 0.8]  # максимум по группе
    first = difficulty.compute_scores(CONFIG, features)
    second = difficulty.compute_scores(CONFIG, features)
    assert first.total.tolist() == second.total.tolist() == [0, 25, 50, 75, 100]
    assert first.components == second.components
    assert first.axes["lines"].tolist() == [0, 25, 50, 75, 100]
    assert first.levels.tolist() == [1, 2, 3, 4, 5]
    assert first.components[0]["subject"]["tag:chibi"] < 0
    assert first.components[4]["subject"][group] > 0
    # Без тега chibi картинка сложнее средней — это записано как отсутствие тега.
    assert first.components[4]["subject"]["no:chibi"] > 0


def test_reasons_point_to_level_side():
    parts = {"lines": {"px:line_length": -0.2}, "subject": {"no:chibi": 0.1, "tag:armor": 0.05}}
    assert difficulty.top_reasons(parts, 1) == [("px:line_length", -0.2)]
    assert [n for n, _ in difficulty.top_reasons(parts, 5)] == ["no:chibi", "tag:armor"]
    assert difficulty.reason_text("px:line_length", -0.2) == "длина линий: ниже средней"
    assert difficulty.reason_text("no:chibi", 0.1) == "сложнее — нет: тег chibi"
    assert difficulty.reason_text("tag:a|b", -0.1) == "проще — тег a и похожие"


def test_ridge_recovers_known_weights():
    rng = np.random.default_rng(1)
    x = rng.random((300, 4))
    true = np.array([1.5, -0.7, 0.0, 0.4])
    y = x @ true + 0.8 + rng.normal(0, 0.01, 300)
    weights, intercept = calibrate.ridge_fit(x, y, 0.01)
    assert weights == pytest.approx(true, abs=0.02)
    assert intercept == pytest.approx(0.8, abs=0.02)
    assert calibrate.spearman(calibrate.held_out_predictions(x, y), y) > 0.98
    assert calibrate.spearman(np.ones(5), np.arange(5.0)) == 0.0


def add_image(conn, number: int, value: float, done: bool = True) -> int:
    """Картинка с файлом, метриками и отметками этапов — без самого файла на диске."""
    cursor = conn.execute(
        "INSERT INTO images (sha256, first_seen) VALUES (?, 'now')", (f"{number:064x}",)
    )
    image = cursor.lastrowid
    conn.execute(
        """INSERT INTO files (image_id, root, rel_path, path_key, size, mtime_ns)
           VALUES (?, 'X:/r', ?, ?, 1, 1)""",
        (image, f"{number}.png", f"x:/r/{number}.png"),
    )
    for name in PIXELS:
        conn.execute("INSERT INTO metrics VALUES (?, ?, ?)", (image, name, value))
    if done:
        stages.mark_done(conn, image, "metrics")
        stages.mark_done(conn, image, "tag", stages.version_of("tag", "wd-eva02-large-v3"))
    return image


@pytest.fixture
def many(conn) -> list[int]:
    return [add_image(conn, n, float(n)) for n in range(1, 81)]


def hide(conn, image: int) -> None:
    """Делает картинку исключённой из выдачи (см. query)."""
    auto(conn, image, "loli", 0.9)
    auto(conn, image, "explicit", 0.9, "rating")


def test_run_stores_axes_and_is_repeatable(conn, config, many):
    waiting = add_image(conn, 500, 1.0, done=False)
    summary = difficulty_stage.run_difficulty(conn, config)
    assert (summary.scored, summary.waiting, summary.excluded) == (80, 1, 0)
    assert summary.levels == {1: 16, 2: 16, 3: 16, 4: 16, 5: 16}
    dump = "SELECT * FROM difficulty ORDER BY image_id"
    first = [tuple(r) for r in conn.execute(dump)]
    difficulty_stage.run_difficulty(conn, config)
    assert [tuple(r) for r in conn.execute(dump)] == first
    row = conn.execute("SELECT * FROM difficulty WHERE image_id = ?", (many[-1],)).fetchone()
    assert (row["score"], row["level"], row["lines"], row["tone"]) == (100, 5, 100, 100)
    assert (row["kind"], row["version"]) == ("drawing", stages.DIFFICULTY_VERSION)
    assert "lines" in json.loads(row["components"])
    assert waiting not in [r.image_id for r in difficulty_stage.scored_rows(conn)]


def test_dry_run_writes_nothing(conn, config, many):
    assert difficulty_stage.run_difficulty(conn, config, dry_run=True).scored == 80
    assert conn.execute("SELECT COUNT(*) FROM difficulty").fetchone()[0] == 0


def test_kind_and_manual_tag_override(conn, config, many):
    auto(conn, many[0], "photorealistic", 0.5)
    auto(conn, many[1], "realistic", 0.5)  # ниже порога метки
    manual(conn, "manual_tags", many[2], "pixel_art", "manual")
    auto(conn, many[3], "chibi", 0.9)
    manual(conn, "manual_tag_blocks", many[3], "chibi")
    summary = difficulty_stage.run_difficulty(conn, config)
    assert summary.kinds == {"drawing": 78, "photo": 1, "pixel_art": 1}
    features, _, _ = difficulty_stage.load_features(conn, config)
    assert features.columns["tag:chibi"].max() == 0


def test_restricted_never_scored_listed_or_rated(conn, config, many, tmp_path):
    hide(conn, many[0])
    summary = difficulty_stage.run_difficulty(conn, config)
    assert (summary.scored, summary.excluded) == (79, 1)
    with pytest.raises(ValueError):
        difficulty_stage.rate(conn, many[0], 1)
    # Теги изменились после расчёта: строка есть, но в выборки не попадает.
    hide(conn, many[1])
    listed = {r.image_id for r in difficulty_stage.scored_rows(conn)}
    assert not listed & set(many[:2])
    assert many[1] not in {r.image_id for r in difficulty_stage.easiest(conn, config, 100)}
    assert many[1] not in {r.image_id for r in calibrate.suggest(conn, 100)}
    page = tmp_path / "ladder.html"
    build_page(conn, config, page, count=100)
    text = page.read_text(encoding="utf-8")
    assert ">1.png<" not in text and ">2.png<" not in text and ">3.png<" in text


def test_easy_filters_by_tags_and_level(conn, config, many):
    for image in many[:10]:
        auto(conn, image, "1girl", 0.9)
    auto(conn, many[0], "multiple_girls", 0.9)
    difficulty_stage.run_difficulty(conn, config)
    rows = difficulty_stage.easiest(conn, config, 3, "1girl -multiple_girls")
    assert [r.image_id for r in rows] == many[1:4]
    assert {r.level for r in difficulty_stage.easiest(conn, config, 100, level=5)} == {5}


def test_rate_replaces_value(conn, many):
    difficulty_stage.rate(conn, many[0], 1)
    difficulty_stage.rate(conn, many[0], 3)
    assert difficulty_stage.ratings(conn) == {many[0]: 3}
    with pytest.raises(ValueError):
        difficulty_stage.rate(conn, many[0], 4)


def test_suggest_covers_levels_and_skips_rated(conn, config, many):
    difficulty_stage.run_difficulty(conn, config)
    difficulty_stage.rate(conn, many[0], 1)
    rows = calibrate.suggest(conn, 10)
    assert len({r.image_id for r in rows}) == 10 and many[0] not in {r.image_id for r in rows}
    assert sorted(r.level for r in rows) == [1, 1, 2, 2, 3, 3, 4, 4, 5, 5]
    assert [r.image_id for r in calibrate.suggest(conn, 10)] == [r.image_id for r in rows]


def test_calibrate_needs_enough_ratings(conn, config, many):
    for image in many[:59]:
        difficulty_stage.rate(conn, image, 2)
    result = calibrate.calibrate(conn, config)
    assert (result.count, result.enough, result.saved) == (59, False, None)


def test_calibrate_saves_only_improvement_and_is_used(conn, config, many):
    # Оценки зависят от тега, которого стартовая формула почти не учитывает.
    chosen = many[::2]
    for image in many:
        if image in chosen:
            auto(conn, image, "gradient_background", 0.9)
        difficulty_stage.rate(conn, image, 3 if image in chosen else 1)
    dry = calibrate.calibrate(conn, config, dry_run=True)
    assert dry.improved and dry.saved is None and not config.weights_path.exists()
    result = calibrate.calibrate(conn, config)
    assert result.after > 0.7 > result.before
    saved = json.loads(config.weights_path.read_text(encoding="utf-8"))
    assert saved["ratings"] == 80 and saved["created_at"]
    assert len(list(config.data_dir.glob("difficulty_weights_*.json"))) == 1

    summary = difficulty_stage.run_difficulty(conn, config)
    assert summary.weights.startswith("calibrated")
    top = difficulty_stage.scored_rows(conn)[-40:]
    assert {r.image_id for r in top} == set(chosen)
    assert difficulty_stage.run_difficulty(conn, config, start_weights=True).weights == "start"


def test_calibrate_without_improvement_saves_nothing(conn, config, many):
    for position, image in enumerate(many):  # оценки в точности по стартовой формуле
        difficulty_stage.rate(conn, image, 1 + position * 3 // 80)
    result = calibrate.calibrate(conn, config)
    assert not result.improved and not config.weights_path.exists()


def test_broken_weights_file_is_reported(config):
    config.weights_path.write_text("{}", encoding="utf-8")
    with pytest.raises(ConfigError):
        difficulty_stage.load_weights(config)


def test_config_overrides_and_example_matches_defaults(tmp_path: Path, root: Path):
    path = write_config(tmp_path, root)
    base = path.read_text(encoding="utf-8")
    path.write_text(base + "[difficulty.tag_weights.subject]\nchibi = -2\n", encoding="utf-8")
    loaded = load_config(path).difficulty
    assert loaded.tag_weights["subject"] == {"chibi": -2.0}
    assert loaded.tag_weights["tone"] == CONFIG.tag_weights["tone"]
    for broken in ("[difficulty]\nlevel_thresholds = [1, 2]\n", "[difficulty.tag_weights.x]\n"):
        path.write_text(base + broken, encoding="utf-8")
        with pytest.raises(ConfigError):
            load_config(path)
    example = tomllib.loads(Path("config.example.toml").read_text(encoding="utf-8"))
    path.write_text(base, encoding="utf-8")
    from gallery.config import _load_difficulty

    assert dataclasses.asdict(_load_difficulty(example["difficulty"])) == dataclasses.asdict(CONFIG)


def test_cli_commands(tmp_path: Path, root: Path, capsys):
    path = write_config(tmp_path, root)
    config = load_config(path)
    from gallery.db import connect

    conn = connect(config.db_path)
    scan(conn, config)
    images = list(stages.active(conn))
    for number, image in enumerate(images):
        for name in PIXELS:
            conn.execute("INSERT INTO metrics VALUES (?, ?, ?)", (image, name, float(number)))
        stages.mark_done(conn, image, "metrics")
        stages.mark_done(conn, image, "tag", stages.version_of("tag", config.tagger.model))
    auto(conn, images[0], "comic", 0.9)
    sha = conn.execute("SELECT sha256 FROM images WHERE id = ?", (images[0],)).fetchone()[0]
    conn.close()
    base = ["--config", str(path)]
    for command in (
        ["difficulty"],
        ["easy", "--n", "2", "--tags", "-comic"],
        ["rate", sha[:12], "2"],
        ["rate-suggest", "--n", "3"],
        ["calibrate", "--dry-run"],
    ):
        assert main(base + command) == 0
    output = capsys.readouterr().out
    assert "Сохранено. Всего оценок: 1" in output
    assert "Мало оценок: 1" in output
