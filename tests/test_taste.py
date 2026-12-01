"""Звёзды, профиль вкуса, предложения, похожие по тегам, персонажи, умные коллекции, миграция."""

from collections import Counter

import pytest

from gallery import db, related, taste, userdata
from gallery.userdata import InvalidInput
from tests.test_difficulty import add_image, hide
from tests.test_query import auto
from tests.test_server import client, ids, keys, listed  # noqa: F401 — фикстуры


def make_index(images: dict[int, str]) -> tuple[dict, Counter]:
    """«hat cat:miku» → пары (имя, категория); без префикса категория general."""
    index = {}
    for image_id, text in images.items():
        pairs = []
        for token in text.split():
            category, _, name = token.rpartition(":")
            pairs.append((name, {"cat": "character", "": "general", "rat": "rating"}[category]))
        index[image_id] = tuple(pairs)
    return index, Counter(pair for pairs in index.values() for pair in pairs)


@pytest.fixture
def gallery_index():
    """100 картинок: «all» у всех, «hat» и персонаж miku — у любимых 1–4 и ещё нескольких."""
    images = {i: "all other rat:general" for i in range(1, 101)}
    for i in (1, 2, 3, 4):
        images[i] = "all hat cat:miku rat:general"
    images[5] = "all hat other"
    images[6] = "all hat cat:miku"
    images[7] = "all once"
    return make_index(images)


def test_profile_finds_distinctive_tags(gallery_index):
    index, counts = gallery_index
    profile = taste.build_profile(index, counts, {1: 2.0, 2: 1.0, 3: 1.0, 7: 1.0}, 3)
    assert {t.name for t in profile.tags.values()} == {"hat", "miku"}  # all и rating не в счёт
    miku = profile.tags[("miku", "character")]
    assert (miku.images, miku.share, miku.base_share) == (3, 0.75, 0.05)
    assert miku.ratio == pytest.approx(15)
    assert profile.size == 4


def test_profile_needs_enough_samples(gallery_index):
    index, counts = gallery_index
    profile = taste.build_profile(index, counts, {1: 1.0, 2: 1.0, 999: 1.0}, 3)
    assert (profile.size, profile.tags) == (2, {})
    assert taste.scores(profile, index) == {}
    assert taste.suggestions(profile, index, set()) == {}


def test_liked_weights():
    index = {1: (), 2: (), 3: ()}
    assert taste.liked_weights({1: 5, 2: 4, 3: 3, 9: 5}, index) == {1: 2.0, 2: 1.0}


def test_scores_and_suggestions(gallery_index):
    index, counts = gallery_index
    profile = taste.build_profile(index, counts, dict.fromkeys((1, 2, 3), 1.0), 3)
    found = taste.scores(profile, index)
    assert set(found) == {1, 2, 3, 4, 5, 6}
    assert found[6] > found[5]  # два совпадения выше одного
    # В предложения не входят свои картинки и те, где совпадение всего одно.
    assert set(taste.suggestions(profile, index, {1, 2, 3})) == {4, 6}


def test_only_best_matches_count():
    tags = {
        (f"t{i}", "general"): taste.ProfileTag(f"t{i}", "general", 2, 1, 0.1, 1.0)
        for i in range(30)
    }
    profile = taste.Profile(5, tags)
    assert taste.score(profile, list(tags)) == taste.TOP_MATCHES


def test_similar_by_tags_prefers_rare_and_characters():
    images = {i: "all filler" for i in range(1, 41)}
    images[1] = "all cat:miku kimono festival"
    images[2] = "all cat:miku swimsuit"  # тот же персонаж, всё остальное другое
    images[3] = "all kimono festival"
    images[4] = "all kimono"  # одна общая деталь — мало
    index, counts = make_index(images)
    found = related.similar_by_tags(index, counts, 1, 10)
    assert {s.image_id for s in found} == {2, 3}
    by_id = {s.image_id: s for s in found}
    assert by_id[2].shared == (("miku", "character"),)  # «all» есть у всех и не значит ничего
    assert all(0 < s.similarity <= 1.000001 for s in found)
    assert related.similar_by_tags(index, counts, 999, 10) == []


def test_characters_counts_and_covers():
    index, _ = make_index(
        {
            1: "solo cat:miku",
            2: "cat:miku cat:rin",
            3: "solo cat:miku",
            4: "cat:rin",
            5: "cat:rin",
            6: "hat",
        }
    )
    found = {c.name: c for c in related.characters(index, {2: 3, 4: 5}, hidden={5})}
    assert [(c.name, c.count) for c in related.characters(index, {}, set())] == [
        ("miku", 3),
        ("rin", 3),
    ]
    assert (found["miku"].count, found["miku"].cover) == (3, 2)  # звёзды важнее одиночной
    assert (found["rin"].count, found["rin"].liked, found["rin"].cover) == (2, 1, 4)
    assert related.characters(index, {}, set())[0].cover == 3  # одиночная и новее


def test_stars_validation_and_row_cleanup(conn):
    conn.execute("INSERT INTO images (sha256, first_seen) VALUES ('a', 'now')")
    for bad in (-1, 6, "5", 2.5):
        with pytest.raises(InvalidInput):
            userdata.set_flags(conn, 1, {"stars": bad})
    with pytest.raises(InvalidInput):
        userdata.set_flags(conn, 1, {"favorite": True})
    userdata.set_flags(conn, 1, {"stars": 3})
    userdata.set_flags(conn, 1, {"drawn": True})  # остальные поля не сбрасываются
    assert conn.execute("SELECT stars, drawn FROM image_flags").fetchone()[:] == (3, 1)
    userdata.set_flags(conn, 1, {"stars": 0, "drawn": False})
    assert conn.execute("SELECT COUNT(*) FROM image_flags").fetchone()[0] == 0


def test_migration_turns_favorites_into_stars(tmp_path, monkeypatch):
    path = tmp_path / "gallery.sqlite"
    with monkeypatch.context() as patch:
        patch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:3])
        old = db.connect(path)
        for number in (1, 2):
            old.execute("INSERT INTO images (sha256, first_seen) VALUES (?, 'now')", (str(number),))
        old.execute("INSERT INTO image_flags VALUES (1, 1, 0, 1, 'note')")
        old.execute("INSERT INTO image_flags VALUES (2, 0, 1, 0, NULL)")
        old.close()
    assert not (tmp_path / "backups").exists()  # новую базу копировать незачем
    conn = db.connect(path)
    rows = conn.execute("SELECT * FROM image_flags ORDER BY image_id").fetchall()
    assert [dict(r) for r in rows] == [
        {"image_id": 1, "hidden": 0, "drawn": 1, "note": "note", "stars": 5},
        {"image_id": 2, "hidden": 1, "drawn": 0, "note": None, "stars": 0},
    ]
    conn.close()
    copy = db.sqlite3.connect(tmp_path / "backups" / "pre_v4.sqlite")
    assert copy.execute("PRAGMA user_version").fetchone()[0] == 3
    assert copy.execute("SELECT favorite FROM image_flags ORDER BY image_id").fetchall() == [
        (1,),
        (0,),
    ]
    copy.close()
    db.connect(path).close()
    assert [p.name for p in (tmp_path / "backups").iterdir()] == ["pre_v4.sqlite"]


# ---------- API ----------


def star(client, image_id: int, stars: int) -> None:  # noqa: F811
    response = client.put(f"/api/images/{image_id}/flags", json={"stars": stars})
    assert response.status_code == 200, response.text


@pytest.fixture
def tagged(conn, ids):  # noqa: F811
    """hat и miku — у sketch, flat, noisy и clear; у cyrillic только общий тег 1girl."""
    for key in ("sketch", "flat", "noisy"):
        auto(conn, ids[key], "hat", 0.9)
        auto(conn, ids[key], "miku", 0.9, "character")
    auto(conn, ids["clear"], "hat", 0.9)
    # Фон: без него эти теги не выделялись бы на фоне галереи из пяти картинок.
    for number in range(1, 11):
        auto(conn, add_image(conn, number, 0.5), "1girl", 0.9)
    return ids


def test_stars_filter_sort_and_batch(client, ids):  # noqa: F811
    star(client, ids["flat"], 2)
    star(client, ids["noisy"], 5)
    assert keys(ids, listed(client, sort="stars", order="desc"))[:2] == ["noisy", "flat"]
    assert keys(ids, listed(client, sort="stars", order="asc"))[:2] == ["flat", "noisy"]
    assert keys(ids, listed(client, stars=3)) == ["noisy"]
    assert set(keys(ids, listed(client, stars="none"))) == {"sketch", "clear", "cyrillic"}
    assert client.get("/api/images", params={"stars": 9}).status_code == 422
    batch = {"ids": [ids["sketch"], ids["clear"]], "stars": 4}
    assert client.post("/api/batch/flags", json=batch).json() == {"changed": 2}
    assert len(listed(client, stars=4)) == 3
    assert client.get("/api/stats").json()["starred"] == 4
    assert client.post("/api/batch/flags", json={**batch, "stars": 6}).status_code == 422


def test_taste_profile_recommendations_and_card(client, tagged):  # noqa: F811
    empty = client.get("/api/taste").json()
    assert (empty["liked"], empty["required"], empty["tags"]) == (0, 3, [])
    assert client.get(f"/api/images/{tagged['clear']}").json()["taste"] == []
    star(client, tagged["sketch"], 5)
    star(client, tagged["flat"], 4)
    assert client.get("/api/taste").json()["liked"] == 2
    star(client, tagged["noisy"], 4)  # профиль строится заново после каждой оценки
    found = client.get("/api/taste").json()
    assert [t["name"] for t in found["characters"]] == ["miku"]
    assert [t["name"] for t in found["tags"]] == ["hat"]
    assert (found["tags"][0]["images"], found["tags"][0]["samples"]) == (3, 3)

    response = client.get(
        "/api/images", params={"sort": "taste", "order": "desc", "stars": "none"}
    ).json()
    first, second = response["items"][:2]
    assert (first["id"], first["why"]) == (tagged["clear"], ["hat"])
    assert second["why"] == []  # без совпадений порядок обычный, объяснять нечего
    card = client.get(f"/api/images/{tagged['clear']}").json()
    assert [r["name"] for r in card["taste"]] == ["hat"]


def test_collection_suggestions(client, tagged):  # noqa: F811
    collection = client.post("/api/collections", json={"name": "c"}).json()["id"]
    batch = {"ids": [tagged["sketch"], tagged["flat"]], "collection_id": collection}
    client.post("/api/batch/collection", json=batch)
    response = client.get("/api/images", params={"suggest": collection}).json()
    # noisy делит с коллекцией два тега; у clear совпадение одно.
    assert keys(tagged, [i["id"] for i in response["items"]]) == ["noisy"]
    assert set(response["items"][0]["why"]) == {"hat", "miku"}
    # Приложение только предлагает: само в коллекцию ничего не добавляет.
    assert len(listed(client, collection=collection)) == 2
    client.post("/api/batch/collection", json={**batch, "ids": [tagged["noisy"]]})
    assert listed(client, suggest=collection) == []
    assert listed(client, suggest=999) == []


def test_similar_by_tags_api(client, tagged):  # noqa: F811
    items = client.get(f"/api/images/{tagged['sketch']}/similar-tags").json()["items"]
    assert set(keys(tagged, [i["id"] for i in items][:2])) == {"flat", "noisy"}
    assert "miku" in items[0]["shared"]
    assert client.get("/api/images/999999/similar-tags").status_code == 404


def test_characters_api(client, tagged):  # noqa: F811
    star(client, tagged["flat"], 4)
    found = client.get("/api/characters").json()["characters"]
    assert [(c["name"], c["count"], c["liked"]) for c in found] == [("miku", 3, 1)]
    assert found[0]["thumb"].startswith(f"/thumbs/{tagged['flat']}?")
    client.put(f"/api/images/{tagged['flat']}/flags", json={"hidden": True})
    assert client.get("/api/characters").json()["characters"][0]["count"] == 2


def test_new_views_never_show_restricted(client, conn, tagged):  # noqa: F811
    for key in ("sketch", "flat", "noisy"):
        star(client, tagged[key], 5)
    collection = client.post("/api/collections", json={"name": "c"}).json()["id"]
    batch = {"ids": [tagged["sketch"], tagged["flat"]], "collection_id": collection}
    client.post("/api/batch/collection", json=batch)
    client.post("/api/smart", json={"name": "s", "params": {"q": "hat"}})
    secret = tagged["noisy"]
    hide(conn, secret)
    assert secret not in listed(client, sort="taste", order="desc")
    assert secret not in listed(client, suggest=collection)
    assert client.get("/api/taste").json()["liked"] == 2
    assert client.get("/api/characters").json()["characters"][0]["count"] == 2
    similar = client.get(f"/api/images/{tagged['sketch']}/similar-tags").json()["items"]
    assert secret not in [i["id"] for i in similar]
    assert client.get(f"/api/images/{secret}/similar-tags").status_code == 404
    assert client.get("/api/smart").json()["smart"][0]["count"] == 3


def test_smart_collections_fill_themselves(client, conn, ids):  # noqa: F811
    body = {"name": " Мои  смайлы ", "params": {"q": "smile", "stars": "", "sort": "name"}}
    created = client.post("/api/smart", json=body)
    assert created.status_code == 201, created.text
    number = created.json()["id"]
    found = client.get("/api/smart").json()["smart"]
    assert found == [
        {"id": number, "name": "Мои смайлы", "params": {"q": "smile", "sort": "name"}, "count": 1}
    ]
    auto(conn, ids["flat"], "smile", 0.9)  # новая картинка попадает сама
    assert client.get("/api/smart").json()["smart"][0]["count"] == 2
    assert client.post("/api/smart", json={**body, "name": "мои смайлы"}).status_code == 409
    for params in ({}, {"unlabeled": "1"}, {"suggest": "1"}, {"diff_min": "abc"}, {"levels": "x"}):
        response = client.post("/api/smart", json={"name": "x", "params": params})
        assert response.status_code in (400, 422), params
    assert client.patch(f"/api/smart/{number}", json={"name": "Другое"}).status_code == 200
    assert client.get("/api/smart").json()["smart"][0]["name"] == "Другое"
    assert client.delete(f"/api/smart/{number}").status_code == 200
    assert client.delete(f"/api/smart/{number}").status_code == 404
    assert len(listed(client)) == len(ids)
