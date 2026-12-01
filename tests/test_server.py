import json
import os

import pytest
from fastapi.testclient import TestClient

from gallery import catalog, jobs, query, server
from gallery.calibrate import CalibrationResult
from gallery.config import ConfigError, load_config
from gallery.db import connect
from gallery.difficulty_stage import DifficultySummary
from gallery.scan import scan
from gallery.thumbs import run_thumbs, thumb_path
from tests.conftest import write_config
from tests.test_difficulty import add_image
from tests.test_query import auto, manual

HEADERS = {"X-Gallery": "1"}
NAMES = {
    "sketch": "sketch.png",
    "flat": "flat.png",
    "noisy": "sub/noisy.jpg",
    "clear": "transparent.png",
    "cyrillic": "Картинка с пробелом.png",
}


@pytest.fixture
def ids(conn, config) -> dict[str, int]:
    """Пять картинок с превью, тегами и разными оценками; cyrillic не оценена."""
    scan(conn, config)
    run_thumbs(conn, config)
    found = {
        key: conn.execute("SELECT image_id FROM files WHERE rel_path = ?", (rel,)).fetchone()[0]
        for key, rel in NAMES.items()
    }
    for number, key in enumerate(("sketch", "flat", "noisy", "clear"), start=1):
        score = number * 22.0
        conn.execute(
            """INSERT INTO difficulty
               (image_id, score, level, lines, tone, subject, kind, version, components)
               VALUES (?, ?, ?, ?, ?, ?, 'drawing', '1', ?)""",
            (
                found[key],
                score,
                number,
                100 - score,
                score,
                score,
                json.dumps({"lines": {"px:line_length": -0.2}, "tone": {}, "subject": {}}),
            ),
        )
    for image in found.values():
        auto(conn, image, "1girl", 0.9)
    auto(conn, found["sketch"], "monochrome", 0.9)
    auto(conn, found["flat"], "comic", 0.9)
    auto(conn, found["noisy"], "smile", 0.9)
    conn.execute("INSERT INTO metrics VALUES (?, 'is_grayscale', 1)", (found["clear"],))
    return found


@pytest.fixture
def client(config, ids):
    app = server.create_app(config)
    with TestClient(app, base_url="http://127.0.0.1", headers=HEADERS) as test_client:
        yield test_client


def listed(client, **params) -> list[int]:
    response = client.get("/api/images", params=params)
    assert response.status_code == 200, response.text
    return [item["id"] for item in response.json()["items"]]


def keys(ids: dict[str, int], found: list[int]) -> list[str]:
    reverse = {v: k for k, v in ids.items()}
    return [reverse[i] for i in found]


def test_list_filters(client, ids):
    everything = set(ids)
    assert set(keys(ids, listed(client))) == everything
    assert keys(ids, listed(client, q="smile")) == ["noisy"]
    assert set(keys(ids, listed(client, q="1girl -smile -comic"))) == everything - {"noisy", "flat"}
    assert set(keys(ids, listed(client, q="smile|comic"))) == {"noisy", "flat"}
    assert set(keys(ids, listed(client, mono=1))) == {"sketch", "clear"}
    assert set(keys(ids, listed(client, hide_unsuitable=1))) == everything - {"flat"}
    assert keys(ids, listed(client, folder="sub")) == ["noisy"]
    assert set(keys(ids, listed(client, levels="1,3"))) == {"sketch", "noisy"}
    assert set(keys(ids, listed(client, level_min=3))) == {"noisy", "clear"}
    assert listed(client, levels="1", level_min=3) == []
    assert set(keys(ids, listed(client, diff_min=30, diff_max=70))) == {"flat", "noisy"}
    assert keys(ids, listed(client, lines_min=70)) == ["sketch"]
    assert client.get("/api/images", params={"q": "nope"}).json()["unknown"] == ["nope"]
    assert client.get("/api/images", params={"levels": "x"}).status_code == 422


def test_list_sorting_and_paging(client, ids):
    ascending = keys(ids, listed(client, sort="difficulty"))
    assert ascending == ["sketch", "flat", "noisy", "clear", "cyrillic"]
    descending = keys(ids, listed(client, sort="difficulty", order="desc"))
    assert descending == ["clear", "noisy", "flat", "sketch", "cyrillic"]  # без оценки — в конце
    assert keys(ids, listed(client, sort="lines"))[:2] == ["clear", "noisy"]
    for sort in catalog.SORTS:
        assert len(listed(client, sort=sort)) == len(ids)
    names = listed(client, sort="name")
    assert keys(ids, names) == sorted(ids, key=lambda k: NAMES[k].rsplit("/")[-1].lower())

    shuffled = listed(client, sort="random", seed=5)
    paged, cursor = [], 0
    while cursor is not None:
        page = client.get(
            "/api/images", params={"sort": "random", "seed": 5, "limit": 2, "cursor": cursor}
        ).json()
        assert page["total"] == len(ids)
        paged += [item["id"] for item in page["items"]]
        cursor = page["next_cursor"]
    assert paged == shuffled
    assert any(listed(client, sort="random", seed=s) != shuffled for s in range(6, 12))
    window = client.get(
        "/api/image-ids", params={"sort": "random", "seed": 5, "start": 1, "end": 3}
    )
    assert window.json()["ids"] == shuffled[1:3]


def test_card_thumb_and_original(client, ids, root):
    card = client.get(f"/api/images/{ids['sketch']}").json()
    assert card["paths"] == [(root / "sketch.png").as_posix()]
    assert [t["name"] for t in card["tags"]] == ["1girl", "monochrome"]
    assert card["difficulty"]["level"] == 1
    assert card["difficulty"]["reasons"][0]["text"] == "длина линий: ниже средней"
    thumb = client.get(f"/thumbs/{ids['sketch']}")
    assert thumb.headers["content-type"] == "image/webp"
    original = client.get(f"/api/images/{ids['sketch']}/file")
    assert original.content == (root / "sketch.png").read_bytes()
    assert original.headers["content-type"] == "image/png"
    assert client.get("/api/images/999999").status_code == 404
    assert client.get("/").status_code == 200
    assert client.get("/app.js").status_code == 200


def test_no_path_traversal(client, config):
    for url in (
        "/%2e%2e/config.toml",
        "/..%2f..%2fconfig.toml",
        "/thumbs/..%2f..%2fgallery.sqlite",
        "/api/images/..%2fconfig/file",
    ):
        response = client.get(url)
        assert response.status_code in (404, 422), url


def test_missing_file_shows_placeholder(client, ids, root):
    (root / "flat.png").unlink()  # scan ещё не запускался
    original = client.get(f"/api/images/{ids['flat']}/file")
    assert original.status_code == 200
    assert original.headers["x-gallery-missing"] == "1"
    assert client.get(f"/api/images/{ids['flat']}").json()["missing"] is True


def test_missing_thumb_shows_placeholder(client, ids, config):
    for path in config.thumbs_dir.rglob("*.webp"):
        path.unlink()
    response = client.get(f"/thumbs/{ids['flat']}")
    assert (response.status_code, response.headers["x-gallery-missing"]) == (200, "1")


def test_requests_from_other_sites_are_rejected(client, ids):
    url = f"/api/images/{ids['sketch']}/flags"
    plain = client.put(url, json={"stars": 5}, headers={"X-Gallery": ""})
    assert plain.status_code == 403
    assert client.get("/api/images", headers={"host": "evil.example"}).status_code == 400
    assert client.get("/").headers["cross-origin-resource-policy"] == "same-origin"


def tag_names(card: dict) -> list[str]:
    return [t["name"] for t in card["tags"]]


def test_manual_tags_and_blocks(client, ids):
    url = f"/api/images/{ids['sketch']}"
    card = client.post(f"{url}/tags", json={"name": "My Ref"}).json()
    assert tag_names(card) == ["1girl", "monochrome", "my_ref"]
    assert keys(ids, listed(client, q="my_ref")) == ["sketch"]
    assert client.get("/api/tags", params={"prefix": "ref"}).json()["tags"][0]["count"] == 1

    card = client.delete(f"{url}/tags", params={"name": "monochrome"}).json()
    assert tag_names(card) == ["1girl", "my_ref"]
    assert card["blocked"] == ["monochrome"]
    assert listed(client, q="monochrome") == []
    assert client.get("/api/tags", params={"prefix": "mono"}).json()["tags"] == []

    card = client.delete(f"{url}/blocks", params={"name": "monochrome"}).json()
    assert card["blocked"] == []
    assert keys(ids, listed(client, q="monochrome")) == ["sketch"]

    card = client.delete(f"{url}/tags", params={"name": "my_ref"}).json()
    assert tag_names(card) == ["1girl", "monochrome"]
    assert card["blocked"] == []  # у ручного тега блокировать нечего
    assert client.get("/api/tags", params={"prefix": "my"}).json()["tags"] == []
    for bad in ("", "-x", "a|b", "explicit", "General"):
        assert client.post(f"{url}/tags", json={"name": bad}).status_code == 400, bad


def test_tag_autocomplete_order(client, ids):
    found = client.get("/api/tags", params={"prefix": ""}).json()["tags"]
    assert (found[0]["name"], found[0]["count"]) == ("1girl", 5)


def available(client, **params) -> list[tuple[str, int]]:
    response = client.get("/api/tags/available", params=params)
    assert response.status_code == 200, response.text
    return [(tag["name"], tag["count"]) for tag in response.json()["tags"]]


def test_available_tags_follow_selection(client, ids):
    everything = available(client)
    assert everything == [("1girl", 5), ("comic", 1), ("monochrome", 1), ("smile", 1)]
    # Выбранный тег не повторяется; остаются только встречающиеся вместе с ним.
    assert available(client, q="smile") == [("1girl", 1)]
    assert available(client, q="1girl -comic") == [("monochrome", 1), ("smile", 1)]
    assert available(client, q="smile comic") == []
    assert available(client, q="smile|comic") == [("1girl", 2), ("comic", 1), ("smile", 1)]
    # Остальные фильтры тоже учитываются, а поиск по названию сохраняется.
    assert available(client, levels="1") == [("1girl", 1), ("monochrome", 1)]
    assert available(client, q="1girl", prefix="mono") == [("monochrome", 1)]
    assert available(client, prefix="zzz") == []


def test_available_tags_are_not_truncated(client, ids, conn):
    for number in range(150):
        auto(conn, ids["flat"], f"extra_{number:03}", 0.9)
    assert len(available(client, q="comic")) == 151


def test_tag_index_follows_edits(client, ids):
    url = f"/api/images/{ids['sketch']}/tags"
    assert ("fresh", 1) not in available(client)
    client.post(url, json={"name": "fresh"})
    assert ("fresh", 1) in available(client)
    assert available(client, q="fresh") == [("1girl", 1), ("monochrome", 1)]
    client.delete(url, params={"name": "1girl"})
    assert available(client)[0] == ("1girl", 4)
    assert available(client, q="fresh") == [("monochrome", 1)]


def test_collections(client, ids):
    created = client.post("/api/collections", json={"name": " Мои  рефы "})
    assert created.status_code == 201
    collection = created.json()["id"]
    assert client.post("/api/collections", json={"name": "мои рефы"}).status_code == 409
    batch = {"ids": [ids["sketch"], ids["flat"], 999999], "collection_id": collection}
    assert client.post("/api/batch/collection", json=batch).json() == {"changed": 2}
    assert set(keys(ids, listed(client, collection=collection))) == {"sketch", "flat"}
    client.post(
        "/api/batch/collection",
        json={"ids": [ids["flat"]], "collection_id": collection, "action": "remove"},
    )
    assert client.get(f"/api/images/{ids['sketch']}").json()["collections"] == [collection]
    client.patch(f"/api/collections/{collection}", json={"name": "Рефы"})
    assert client.get("/api/collections").json()["collections"] == [
        {"id": collection, "name": "Рефы", "count": 1}
    ]
    assert client.delete(f"/api/collections/{collection}").status_code == 200
    assert client.get("/api/collections").json()["collections"] == []
    assert len(listed(client)) == len(ids)
    assert client.delete(f"/api/collections/{collection}").status_code == 404


def test_flags_ratings_and_batches(client, ids, conn):
    url = f"/api/images/{ids['sketch']}"
    flags = client.put(f"{url}/flags", json={"stars": 4, "note": "рука"}).json()
    assert flags == {"stars": 4, "hidden": False, "drawn": False, "note": "рука"}
    assert keys(ids, listed(client, stars=4)) == ["sketch"]
    assert listed(client, stars=5) == []
    assert "sketch" not in keys(ids, listed(client, stars="none"))
    client.put(f"{url}/flags", json={"drawn": True})
    assert "sketch" not in keys(ids, listed(client, hide_drawn=1))
    client.put(f"{url}/flags", json={"hidden": True})
    assert "sketch" not in keys(ids, listed(client))
    assert "sketch" in keys(ids, listed(client, show_hidden=1))
    client.put(f"{url}/flags", json={"stars": 0, "hidden": False, "drawn": False, "note": ""})
    assert conn.execute("SELECT COUNT(*) FROM image_flags").fetchone()[0] == 0

    assert client.put(f"{url}/rating", json={"value": 2}).json() == {"rating": 2, "total": 1}
    assert client.put(f"{url}/rating", json={"value": 3}).json() == {"rating": 3, "total": 1}
    assert client.put(f"{url}/rating", json={"value": 4}).status_code == 422
    assert client.put(f"{url}/rating", json={"value": None}).json() == {"rating": None, "total": 0}

    both = [ids["sketch"], ids["flat"]]
    assert client.post("/api/batch/flags", json={"ids": both, "hidden": True}).json() == {
        "changed": 2
    }
    assert len(listed(client)) == len(ids) - 2
    client.post("/api/batch/tags", json={"ids": both, "add": ["pack"], "remove": ["1girl"]})
    assert set(keys(ids, listed(client, q="pack -1girl", show_hidden=1))) == {"sketch", "flat"}
    counts = {t["name"]: t["count"] for t in client.get("/api/tags").json()["tags"]}
    assert (counts["pack"], counts["1girl"]) == (2, 3)
    stats = client.get("/api/stats").json()
    assert (stats["images"], stats["hidden"], stats["scored"]) == (5, 2, 4)


def test_restricted_images_do_not_exist_for_api(config, ids, conn):
    secret = ids["noisy"]
    auto(conn, secret, "loli", 0.9)
    auto(conn, secret, "nude", 0.9)
    with TestClient(server.create_app(config), base_url="http://127.0.0.1", headers=HEADERS) as c:
        assert secret not in listed(c, show_hidden=1)
        assert secret not in listed(c, q="smile")
        for url in ("", "/file", "/similar"):
            assert c.get(f"/api/images/{secret}{url}").status_code == 404
        assert c.get(f"/thumbs/{secret}").status_code == 404
        assert c.post(f"/api/open/{secret}").status_code == 404
        assert c.post(f"/api/images/{secret}/tags", json={"name": "x"}).status_code == 404
        assert c.put(f"/api/images/{secret}/rating", json={"value": 1}).status_code == 404
        assert c.put(f"/api/images/{secret}/flags", json={"drawn": True}).status_code == 404
        batch = {"ids": [secret], "drawn": True}
        assert c.post("/api/batch/flags", json=batch).json() == {"changed": 0}
        tags = {t["name"]: t["count"] for t in c.get("/api/tags").json()["tags"]}
        assert "smile" not in tags
        assert tags["1girl"] == len(ids) - 1
        assert c.get("/api/stats").json()["images"] == len(ids) - 1
        others = c.get(f"/api/images/{ids['sketch']}/similar").json()["items"]
        assert secret not in [item["id"] for item in others]


def test_manual_tag_can_restrict_immediately(client, ids, conn):
    image = ids["flat"]
    auto(conn, image, "child", 0.9)  # чужая запись: сервер заметит её сам
    assert image in listed(client)
    client.get("/api/tags")
    response = client.post(f"/api/images/{image}/tags", json={"name": "nude"})
    assert response.json() == {"removed": True}
    assert image not in listed(client)
    assert client.get(f"/api/images/{image}").status_code == 404
    counts = {t["name"]: t["count"] for t in client.get("/api/tags").json()["tags"]}
    assert counts["1girl"] == len(ids) - 1
    assert "nude" not in counts


def test_external_changes_are_picked_up(client, ids, config):
    assert listed(client, q="outside") == []
    other = connect(config.db_path)
    manual(other, "manual_tags", ids["sketch"], "outside", "manual")
    other.close()
    assert keys(ids, listed(client, q="outside")) == ["sketch"]


def test_user_data_survives_rename_and_rescan(client, ids, config, conn, root):
    url = f"/api/images/{ids['sketch']}"
    client.post(f"{url}/tags", json={"name": "keep_me"})
    client.delete(f"{url}/tags", params={"name": "monochrome"})
    client.put(f"{url}/flags", json={"stars": 5})
    client.put(f"{url}/rating", json={"value": 1})
    (root / "moved").mkdir()
    os.replace(root / "sketch.png", root / "moved" / "новое имя.png")
    scan(conn, config)
    run_thumbs(conn, config)
    card = client.get(url).json()
    assert card["paths"] == [(root / "moved" / "новое имя.png").as_posix()]
    assert "keep_me" in tag_names(card)
    assert card["blocked"] == ["monochrome"]
    assert (card["flags"]["stars"], card["rating"]) == (5, 1)
    assert keys(ids, listed(client, q="keep_me")) == ["sketch"]


def test_images_without_files_are_hidden_after_scan(client, ids, config, conn, root):
    (root / "flat.png").unlink()
    scan(conn, config)
    assert ids["flat"] not in listed(client)


def test_similar(client, ids, conn):
    conn.execute("UPDATE images SET phash = 0 WHERE id = ?", (ids["sketch"],))
    conn.execute("UPDATE images SET phash = 7 WHERE id = ?", (ids["flat"],))
    conn.execute("UPDATE images SET phash = 1 WHERE id = ?", (ids["noisy"],))
    conn.execute("UPDATE images SET phash = -1 WHERE id IN (?, ?)", (ids["clear"], ids["cyrillic"]))
    items = client.get(f"/api/images/{ids['sketch']}/similar").json()["items"]
    assert [(item["id"], item["distance"]) for item in items] == [
        (ids["noisy"], 1),
        (ids["flat"], 3),
    ]


def test_open_in_explorer(client, ids, monkeypatch, root):
    calls = []
    monkeypatch.setattr(server.subprocess, "Popen", calls.append)
    assert client.post(f"/api/open/{ids['cyrillic']}").status_code == 200
    path = str(root / "Картинка с пробелом.png")
    if os.sep == "\\":
        assert calls == [f'explorer.exe /select,"{path}"']
    (root / "Картинка с пробелом.png").unlink()
    assert client.post(f"/api/open/{ids['cyrillic']}").status_code == 404
    assert len(calls) == 1


def test_calibration_runs_in_background(client, config, conn):
    assert client.get("/api/calibrate").json() == {"state": "idle"}
    assert client.post("/api/calibrate").status_code == 202
    client.app.state.job.join(30)
    done = client.get("/api/calibrate").json()
    assert done["state"] == "done", done
    assert done["report"]["enough"] is False
    assert done["recalculated"] is None


def test_rate_suggest(client, ids, conn):
    extra = [add_image(conn, number, number) for number in range(1, 4)]
    for number, image in enumerate(extra, start=1):
        conn.execute(
            """INSERT INTO difficulty (image_id, score, level, version, components)
               VALUES (?, ?, ?, '1', '{}')""",
            (image, number * 10, number),
        )
    found = client.get("/api/rate-suggest", params={"count": 20}).json()["ids"]
    assert set(found) >= set(extra)
    client.put(f"/api/images/{found[0]}/rating", json={"value": 1})
    assert found[0] not in client.get("/api/rate-suggest").json()["ids"]


def test_filter_ids_matches_search(conn, config, ids):
    terms = query.parse_query("1girl -smile")
    visible = set(ids.values())
    assert query.filter_ids(conn, config.tagger, terms, visible) == query.search_ids(
        conn, config.tagger, terms
    )


def test_server_config(tmp_path, root):
    path = write_config(tmp_path, root)
    assert load_config(path).server.port == 8765
    base = path.read_text(encoding="utf-8")
    path.write_text(base + '[server]\nport = 9000\nhost = "127.0.0.1"\n', encoding="utf-8")
    assert load_config(path).server.port == 9000
    path.write_text(base + '[server]\nhost = "0.0.0.0"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="server.host"):
        load_config(path)


def test_saved_calibration_recalculates_scores(config, monkeypatch):
    result = CalibrationResult(count=60, required=60, before=0.1, after=0.5, saved="w.json")
    recalculated = []
    monkeypatch.setattr(jobs, "calibrate", lambda conn, cfg: result)
    monkeypatch.setattr(
        jobs, "run_difficulty", lambda conn, cfg: recalculated.append(1) or DifficultySummary(7)
    )
    job = jobs.CalibrationJob(config)
    assert job.start()
    job.join(30)
    state = job.status()
    assert (state["state"], state["recalculated"]["scored"], recalculated) == ("done", 7, [1])
    assert state["report"]["improved"] is True


def test_failed_calibration_is_reported(config, monkeypatch):
    def fail(conn, cfg):
        raise ConfigError("сломанный файл весов")

    monkeypatch.setattr(jobs, "calibrate", fail)
    job = jobs.CalibrationJob(config)
    job.start()
    job.join(30)
    assert job.status() == {"state": "error", "error": "сломанный файл весов"}


def test_delete_image_removes_file_thumb_and_data(client, ids, conn, config, root):
    victim = ids["sketch"]
    sha = conn.execute("SELECT sha256 FROM images WHERE id = ?", (victim,)).fetchone()[0]
    thumb = thumb_path(config.thumbs_dir, sha)
    client.put(f"/api/images/{victim}/flags", json={"stars": 4})
    client.post(f"/api/images/{victim}/tags", json={"name": "mine"})
    assert thumb.is_file()

    answer = client.delete(f"/api/images/{victim}")
    assert answer.json() == {"deleted": True, "files": 1}
    assert not (root / "sketch.png").exists()
    assert not thumb.exists()
    assert conn.execute("SELECT COUNT(*) FROM images WHERE id = ?", (victim,)).fetchone()[0] == 0
    for table in ("files", "image_flags", "manual_tags", "auto_tags", "difficulty"):
        assert (
            conn.execute(f"SELECT COUNT(*) FROM {table} WHERE image_id = ?", (victim,)).fetchone()[
                0
            ]
            == 0
        )
    assert victim not in listed(client)
    assert client.delete(f"/api/images/{victim}").status_code == 404
    assert (root / "flat.png").exists()  # соседние не тронуты


def test_delete_image_refuses_paths_outside_roots(client, ids, conn, tmp_path):
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"x")
    conn.execute(
        "UPDATE files SET root = ?, rel_path = ?, path_key = ? WHERE image_id = ?",
        (tmp_path.as_posix(), "outside.png", "x:/outside", ids["flat"]),
    )
    assert client.delete(f"/api/images/{ids['flat']}").status_code == 409
    assert outside.exists()


def test_then_taste_breaks_ties(client, ids, monkeypatch):
    """Звёзды равны у всех — порядок задаёт вкус, а не id."""
    order = [ids["noisy"], ids["clear"], ids["flat"]]
    scores = {image: float(len(order) - n) for n, image in enumerate(order)}
    monkeypatch.setattr(
        server.Library, "_sort_values", lambda self, sort: scores if sort == "taste" else {}
    )
    found = listed(client, sort="stars", order="desc", then="taste")
    assert found[:3] == order
    assert listed(client, sort="stars", order="asc", then="taste")[:3] == order


def test_sort_items_tiebreak_for_rated_and_unrated():
    def item(number: int, stars_score: float | None) -> catalog.Item:
        scores = {} if stars_score is None else {"difficulty": stars_score}
        return catalog.Item(number, "h", 1, 1, "", None, "a.png", 1, number, scores)

    items = [item(1, 50.0), item(2, 50.0), item(3, 50.0), item(4, None), item(5, None)]
    taste = {1: 0.1, 2: 0.9, 3: 0.5, 5: 0.7}
    for descending in (False, True):
        found = catalog.sort_items(items, "difficulty", descending, tiebreak=taste)
        assert [i.id for i in found] == [2, 3, 1, 5, 4]
    # без вкуса прежнее поведение: равные по id
    assert [i.id for i in catalog.sort_items(items, "difficulty")] == [1, 2, 3, 4, 5]
