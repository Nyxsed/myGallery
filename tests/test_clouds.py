"""Облака тегов: отбор от двух совпадений, порядок, API и миграция."""

import sqlite3

import pytest

from gallery import clouds, db
from gallery.userdata import InvalidInput, NameTaken
from tests.test_difficulty import hide
from tests.test_query import auto, manual
from tests.test_server import client, ids, keys, listed  # noqa: F401 — фикстуры

CLOUD = ["1girl", "monochrome", "smile", "hat"]


@pytest.fixture
def tagged(conn, ids):  # noqa: F811
    """У всех есть 1girl; совпадений с CLOUD: sketch 3, noisy 2, flat 2, остальные 1."""
    auto(conn, ids["sketch"], "hat", 0.9)
    manual(conn, "manual_tags", ids["flat"], "hat", "manual")
    return ids


def make(client, name="Набор", tags=CLOUD) -> int:  # noqa: F811
    response = client.post("/api/clouds", json={"name": name, "tags": tags})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_matches_counts_and_threshold():
    index = {
        1: (("a", "general"), ("b", "general"), ("c", "general")),
        2: (("a", "general"), ("b", "manual")),
        3: (("a", "general"), ("z", "general")),
        4: (),
    }
    assert clouds.matches(index, ["a", "b", "c"]) == {1: 3, 2: 2}


def test_normalize_tags():
    assert clouds.normalize_tags(["Long Hair", "long_hair", "hat"]) == ["long_hair", "hat"]
    for bad in (["one"], ["one", "One"], ["a", "-b"], ["a", "b|c"], [f"t{i}" for i in range(51)]):
        with pytest.raises(InvalidInput):
            clouds.normalize_tags(bad)


def test_storage_and_unique_names(conn):
    first = clouds.create(conn, "  Мои   позы ", ["a", "b"])
    with pytest.raises(NameTaken):
        clouds.create(conn, "мои позы", ["c", "d"])
    clouds.update(conn, first, "Мои позы", ["b", "c"])  # своё имя не считается занятым
    assert clouds.load_all(conn) == [{"id": first, "name": "Мои позы", "tags": ["b", "c"]}]
    clouds.delete(conn, first)
    assert clouds.get_tags(conn, first) is None


def test_cloud_listing_ranks_by_matches(client, tagged):  # noqa: F811
    cloud = make(client)
    found = keys(tagged, listed(client, cloud=cloud, sort="difficulty"))
    # Три совпадения — первой; при двух совпадениях действует обычная сортировка.
    assert found == ["sketch", "flat", "noisy"]
    reverse = keys(tagged, listed(client, cloud=cloud, sort="difficulty", order="desc"))
    assert reverse == ["sketch", "noisy", "flat"]
    items = client.get("/api/images", params={"cloud": cloud}).json()["items"]
    assert [item["matched"] for item in items] == [3, 2, 2]
    assert "matched" not in client.get("/api/images").json()["items"][0]


def test_cloud_combines_with_filters_and_can_skip_ranking(client, tagged):  # noqa: F811
    cloud = make(client)
    assert keys(tagged, listed(client, cloud=cloud, q="-comic -monochrome")) == ["noisy"]
    unranked = listed(client, cloud=cloud, sort="difficulty", order="desc", cloud_ranked=0)
    assert keys(tagged, unranked) == ["noisy", "flat", "sketch"]
    position = client.get("/api/image-ids", params={"cloud": cloud, "end": 10}).json()["ids"]
    assert position == listed(client, cloud=cloud)
    assert listed(client, cloud=999) == []


def test_cloud_follows_tag_edits(client, tagged):  # noqa: F811
    cloud = make(client)
    assert client.get("/api/clouds").json()["clouds"][0]["count"] == 3
    client.delete(f"/api/images/{tagged['noisy']}/tags", params={"name": "smile"})
    assert set(keys(tagged, listed(client, cloud=cloud))) == {"sketch", "flat"}
    client.post(f"/api/images/{tagged['clear']}/tags", json={"name": "smile"})
    assert set(keys(tagged, listed(client, cloud=cloud))) == {"sketch", "flat", "clear"}
    assert client.get("/api/clouds").json()["clouds"][0]["count"] == 3


def test_cloud_never_shows_restricted(client, conn, tagged):  # noqa: F811
    cloud = make(client)
    hide(conn, tagged["sketch"])
    assert set(keys(tagged, listed(client, cloud=cloud))) == {"flat", "noisy"}
    assert client.get("/api/clouds").json()["clouds"][0]["count"] == 2


def test_cloud_api_changes_and_errors(client, tagged):  # noqa: F811
    cloud = make(client)
    body = {"name": "Набор", "tags": ["1girl", "comic"]}
    assert client.put(f"/api/clouds/{cloud}", json=body).status_code == 200
    assert keys(tagged, listed(client, cloud=cloud)) == ["flat"]
    assert client.post("/api/clouds", json=body).status_code == 409
    assert client.post("/api/clouds", json={"name": "x", "tags": ["one"]}).status_code == 400
    assert client.put("/api/clouds/999", json=body).status_code == 404
    assert client.delete(f"/api/clouds/{cloud}").status_code == 200
    assert client.delete(f"/api/clouds/{cloud}").status_code == 404
    assert client.get("/api/clouds").json() == {"clouds": []}
    foreign = client.post("/api/clouds", json=body, headers={"X-Gallery": "0"})
    assert foreign.status_code == 403


def test_migration_from_v2_keeps_data(tmp_path, monkeypatch):
    path = tmp_path / "old.sqlite"
    with monkeypatch.context() as patch:
        patch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:2])
        old = db.connect(path)
        old.execute("INSERT INTO collections (name, created_at) VALUES ('c', 'now')")
        old.close()
    conn = db.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    assert conn.execute("SELECT name FROM collections").fetchone()[0] == "c"
    assert clouds.create(conn, "n", ["a", "b"]) == 1
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO tag_clouds (name, tags, created_at) VALUES ('n', '[]', 'x')")
    conn.close()
