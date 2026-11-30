import dataclasses

import pytest

from gallery import query, stages
from gallery.cli import main
from gallery.config import ConfigError, TaggerConfig, load_config
from gallery.db import utcnow
from gallery.scan import scan
from tests.conftest import write_config

TAGGER = TaggerConfig()


@pytest.fixture
def ids(conn, config) -> list[int]:
    scan(conn, config)
    return list(stages.active(conn))


def tag_id(conn, name: str, category: str = "general") -> int:
    conn.execute("INSERT OR IGNORE INTO tags (name, category) VALUES (?, ?)", (name, category))
    return conn.execute(
        "SELECT id FROM tags WHERE name = ? AND category = ?", (name, category)
    ).fetchone()[0]


def auto(conn, image_id, name, score, category="general", model=TAGGER.model):
    conn.execute(
        "INSERT INTO auto_tags VALUES (?, ?, ?, ?)",
        (image_id, tag_id(conn, name, category), model, score),
    )


def manual(conn, table, image_id, name, category="general"):
    conn.execute(
        f"INSERT INTO {table} VALUES (?, ?, ?)",
        (image_id, tag_id(conn, name, category), utcnow()),
    )


def names(conn, image_id, tagger=TAGGER) -> list[str]:
    return [t.name for t in query.effective_tags(conn, tagger, image_id)]


def test_effective_tags_thresholds_rating_and_manual(conn, ids):
    image = ids[0]
    auto(conn, image, "general", 0.7, "rating")
    auto(conn, image, "sensitive", 0.6, "rating")
    auto(conn, image, "1girl", 0.35)
    auto(conn, image, "smile", 0.34)
    auto(conn, image, "hero", 0.9, "character")
    auto(conn, image, "other_hero", 0.8, "character")
    auto(conn, image, "solo", 0.9)
    auto(conn, image, "alien_model_tag", 0.9, model="wd-swinv2-v3")
    manual(conn, "manual_tag_blocks", image, "solo")
    manual(conn, "manual_tags", image, "my_ref", "manual")

    assert names(conn, image) == ["general", "hero", "1girl", "my_ref"]
    assert query.effective_tags(conn, TAGGER, image)[-1].source == "manual"
    # Пороги применяются при запросе: тот же набор строк даёт другой список.
    loose = dataclasses.replace(TAGGER, default_threshold=0.3, character_threshold=0.75)
    assert names(conn, image, loose) == [
        "general",
        "hero",
        "other_hero",
        "1girl",
        "smile",
        "my_ref",
    ]


def test_manual_tag_replaces_auto_with_same_name(conn, ids):
    auto(conn, ids[0], "1girl", 0.9)
    manual(conn, "manual_tags", ids[0], "1girl", "manual")
    [tag] = query.effective_tags(conn, TAGGER, ids[0])
    assert (tag.source, tag.score) == ("manual", None)


def test_parse_query():
    assert query.parse_query("1girl  Monochrome -multiple_girls a|b -c|d") == [
        query.Term(("1girl",)),
        query.Term(("monochrome",)),
        query.Term(("multiple_girls",), negated=True),
        query.Term(("a", "b")),
        query.Term(("c", "d"), negated=True),
    ]
    assert query.parse_query("  | ") == []


def test_search(conn, ids):
    first, second, third = ids[:3]
    for image in (first, second, third):
        auto(conn, image, "1girl", 0.9)
    auto(conn, first, "monochrome", 0.8)
    auto(conn, second, "monochrome", 0.8)
    auto(conn, second, "multiple_girls", 0.8)
    auto(conn, third, "sketch", 0.1)  # ниже порога
    manual(conn, "manual_tags", third, "fav_ref", "manual")

    def search(text):
        return query.search_ids(conn, TAGGER, query.parse_query(text))

    assert search("1girl monochrome -multiple_girls") == {first}
    assert search("monochrome|fav_ref") == {first, second, third}
    assert search("sketch") == set()
    assert search("-monochrome 1girl") == {third}
    manual(conn, "manual_tag_blocks", first, "monochrome")
    assert search("monochrome") == {second}


def test_find_reports_unknown_tags_and_skips_missing(conn, config, root, ids):
    for image in ids:
        auto(conn, image, "1girl", 0.9)
    (root / "flat.png").unlink()
    scan(conn, config)
    result = query.find(conn, TAGGER, "1girl nope")
    assert (result.paths, result.unknown) == ([], ["nope"])
    assert len(query.find(conn, TAGGER, "1girl").paths) == len(ids) - 1
    assert query.find(conn, TAGGER, "").paths == []


def test_top_tags_counts_images_once(conn, ids):
    auto(conn, ids[0], "1girl", 0.9)
    auto(conn, ids[1], "1girl", 0.9)
    auto(conn, ids[1], "solo", 0.9)
    manual(conn, "manual_tags", ids[1], "solo", "manual")
    assert [(n, c) for n, _, c in query.top_tags(conn, TAGGER, 10)] == [("1girl", 2), ("solo", 1)]


def test_restricted_images_never_appear(conn, ids):
    safe_child, explicit_adult, hidden_by_rating, hidden_by_tag = ids[:4]
    for image in ids[:4]:
        auto(conn, image, "marker", 0.9)
    auto(conn, safe_child, "child", 0.9)
    auto(conn, safe_child, "general", 0.9, "rating")
    auto(conn, explicit_adult, "explicit", 0.9, "rating")
    auto(conn, hidden_by_rating, "loli", 0.25)  # ниже порога показа, но признак учтён
    auto(conn, hidden_by_rating, "questionable", 0.8, "rating")
    auto(conn, hidden_by_tag, "shota", 0.9)
    auto(conn, hidden_by_tag, "nude", 0.9)
    manual(conn, "manual_tag_blocks", hidden_by_tag, "shota")  # блокировка не снимает

    assert query.restricted_ids(conn) == {hidden_by_rating, hidden_by_tag}
    found = query.search_ids(conn, TAGGER, query.parse_query("marker"))
    assert found == {safe_child, explicit_adult}
    assert dict((n, c) for n, _, c in query.top_tags(conn, TAGGER, 20))["marker"] == 2


def test_resolve_image(conn, config, root, ids):
    sha = conn.execute("SELECT sha256 FROM images WHERE id = ?", (ids[0],)).fetchone()[0]
    assert query.resolve_image(conn, sha[:10]) == [ids[0]]
    assert query.resolve_image(conn, str(root / "FLAT.png"))
    assert query.resolve_image(conn, "нет такого") == []


def test_display_name():
    assert query.display_name("long_hair") == "long hair"
    assert query.display_name("^_^") == "^_^"
    assert query.display_name("||_||") == "||_||"


def test_tagger_config(tmp_path, root):
    path = write_config(tmp_path, root)
    assert load_config(path).tagger == TAGGER
    path.write_text(
        path.read_text(encoding="utf-8") + "[tagger]\nbatch_size = 4\ndefault_threshold = 0.5\n",
        encoding="utf-8",
    )
    assert load_config(path).tagger == TaggerConfig(batch_size=4, default_threshold=0.5)
    path.write_text(path.read_text(encoding="utf-8") + "store_min_score = 0.9\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="store_min_score"):
        load_config(path)


def test_cli_tag_commands(tmp_path, root, capsys):
    path = str(write_config(tmp_path, root))
    assert main(["--config", path, "scan"]) == 0
    for command in (["status"], ["tags", "top"], ["find", "-comic"], ["models", "list"]):
        assert main(["--config", path, *command]) == 0
    assert main(["--config", path, "tag", "--drop-model", TAGGER.model]) == 0
    output = capsys.readouterr().out
    assert "1:wd-eva02-large-v3" in output
    assert "Это только план" in output
