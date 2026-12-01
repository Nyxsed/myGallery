"""Неразмеченные картинки: только своя категория, ни поиска, ни статистики."""

from gallery import query, stages
from gallery.scan import scan
from tests.test_query import TAGGER, auto, manual
from tests.test_server import client, ids, keys, listed  # noqa: F401  (фикстуры)


def test_unlabeled_definition(conn, config):
    scan(conn, config)
    tagged, forced, failed, empty = list(stages.active(conn))[:4]
    version = stages.version_of("tag", TAGGER.model)
    auto(conn, tagged, "1girl", 0.9)
    stages.mark_done(conn, tagged, "tag", version)
    auto(conn, forced, "1girl", 0.9)  # отметку этапа сняли (--force), теги остались
    stages.mark_error(conn, failed, "tag", "не открылась", version)
    stages.mark_done(conn, empty, "tag", version)  # модель видела, тегов выше порога нет
    manual(conn, "manual_tags", failed, "mine", "manual")
    missed = query.unlabeled_ids(conn)
    assert failed in missed
    assert not missed & {tagged, forced, empty}
    assert query.find(conn, TAGGER, "mine").paths == []
    assert len(query.find(conn, TAGGER, "-comic").paths) == 3
    assert [name for name, _, _ in query.top_tags(conn, TAGGER, 10)] == ["1girl"]


def test_server_keeps_unlabeled_apart(client, conn, ids):  # noqa: F811
    conn.execute("DELETE FROM auto_tags WHERE image_id = ?", (ids["cyrillic"],))
    manual(conn, "manual_tags", ids["cyrillic"], "only_here", "manual")
    everything = set(ids)

    assert set(keys(ids, listed(client))) == everything - {"cyrillic"}
    assert listed(client, q="only_here") == []
    assert keys(ids, listed(client, unlabeled=1)) == ["cyrillic"]

    stats = client.get("/api/stats").json()
    assert (stats["images"], stats["unlabeled"]) == (4, 1)
    tags = client.get("/api/tags", params={"prefix": "only"}).json()["tags"]
    assert tags == []
    for key in ids:
        found = client.get(f"/api/images/{ids[key]}/similar", params={"count": 100})
        assert ids["cyrillic"] not in [item["id"] for item in found.json()["items"]]
    practice = client.get("/api/image-ids", params={"sort": "random", "end": 100}).json()
    assert ids["cyrillic"] not in practice["ids"]
    # Посмотреть саму картинку в её категории можно.
    assert client.get(f"/api/images/{ids['cyrillic']}").status_code == 200

    collection = client.post("/api/collections", json={"name": "набор"}).json()["id"]
    body = {"ids": [ids["cyrillic"], ids["flat"]], "collection_id": collection}
    client.post("/api/batch/collection", json=body)
    assert client.get("/api/collections").json()["collections"][0]["count"] == 1
    assert keys(ids, listed(client, collection=collection)) == ["flat"]
