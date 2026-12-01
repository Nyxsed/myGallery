"""update: порядок этапов, пробный запуск, блокировка, запуск из веб-интерфейса."""

import json
import os
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from gallery import lockfile, server, stages, update
from gallery.cli import main
from gallery.jobs import UpdateJob
from gallery.scan import scan
from gallery.tag_stage import run_tag
from gallery.update import STEPS, plan_update, run_update, select_steps
from tests.fixtures import flat, save, sketch
from tests.test_query import manual
from tests.test_tag_stage import FakeTagger


def fake_tag(conn, config, limit=None):
    return {"tag": lambda: run_tag(conn, config, limit=limit, tagger=FakeTagger())}


def update_all(conn, config, limit=None):
    return run_update(conn, config, list(STEPS), limit, runners=fake_tag(conn, config, limit))


def by_name(results):
    return {r.name: r for r in results}


def image_of(conn, rel_path: str) -> int:
    row = conn.execute(
        "SELECT image_id FROM files WHERE rel_path = ? AND missing_since IS NULL", (rel_path,)
    ).fetchone()
    return row[0]


def dump(conn) -> list[str]:
    return list(conn.iterdump())


def test_select_steps():
    assert select_steps() == list(STEPS)
    assert select_steps(only=["tag", "scan"]) == ["scan", "tag"]
    assert select_steps(skip=["tag", "difficulty"]) == ["scan", "thumbs", "metrics"]
    assert select_steps(only=["tag"], skip=["tag"]) == []


def test_full_scenario_processes_only_changes(conn, config, root):
    first = by_name(update_all(conn, config))
    assert [r.error for r in first.values()] == [None] * len(STEPS)
    assert first["thumbs"].counters["created"] == 5  # шестой файл битый
    renamed = image_of(conn, "sketch.png")
    manual(conn, "manual_tags", renamed, "my_tag")

    # Новые, удалённые, переименованный и изменённый файлы.
    for number in range(5):
        save(sketch((300 + number, 200)), root / "new" / f"{number}.png")
    (root / "flat.png").unlink()
    (root / "transparent.png").unlink()
    (root / "sketch.png").rename(root / "sub" / "renamed.png")
    save(flat((410, 300)), root / "sub" / "noisy.jpg", quality=90)

    before = dump(conn)
    plan = plan_update(conn, config, list(STEPS))
    assert dump(conn) == before  # пробный запуск ничего не меняет
    assert (plan.scan["new"], plan.scan["modified"], plan.scan["moved"]) == (5, 1, 1)
    assert plan.scan["missing"] == 2
    assert plan.waiting == {"thumbs": 6, "metrics": 6, "tag": 6}

    second = by_name(update_all(conn, config))
    assert second["thumbs"].counters["created"] == 6
    assert second["metrics"].counters["computed"] == 6
    assert second["tag"].counters["tagged"] == 6
    assert image_of(conn, "sub/renamed.png") == renamed
    tagged = conn.execute("SELECT image_id FROM manual_tags").fetchall()
    assert [row[0] for row in tagged] == [renamed]

    third = by_name(update_all(conn, config))
    assert third["thumbs"].counters == {"created": 0, "reused": 0, "errors": 0}
    assert third["tag"].counters["tagged"] == 0
    assert len(list(config.backups_dir.glob("gallery_*.sqlite"))) == 3


def test_limit_applies_to_queued_stages(conn, config):
    results = by_name(update_all(conn, config, limit=2))
    assert results["scan"].counters["new"] == 6
    assert results["thumbs"].counters["created"] == 2
    assert results["tag"].counters["tagged"] == 2
    assert plan_update(conn, config, ["thumbs"], limit=1).waiting == {"thumbs": 1}


def test_failed_stage_does_not_stop_others(conn, config):
    def broken_tag():
        raise RuntimeError("нет модели")

    results = by_name(run_update(conn, config, list(STEPS), runners={"tag": broken_tag}))
    assert "нет модели" in results["tag"].error
    assert results["difficulty"].error is None
    status = json.loads(update.status_path(config).read_text(encoding="utf-8"))
    assert status["state"] == "error"
    assert "tag" in status["error"]
    assert not update.lock_path(config).exists()


def test_failed_scan_stops_update(conn, config):
    def broken_scan():
        raise OSError("диск отключён")

    results = run_update(conn, config, list(STEPS), runners={"scan": broken_scan})
    assert [r.name for r in results] == ["scan"]


def test_lock_is_exclusive(tmp_path):
    path = tmp_path / "update.lock"
    with lockfile.locked(path):
        assert lockfile.holder(path) == os.getpid()
        with pytest.raises(lockfile.Busy), lockfile.locked(path):
            pass
        assert path.exists()  # чужую блокировку неудачная попытка не снимает
    assert not path.exists()


def test_stale_lock_is_taken_over(tmp_path):
    path = tmp_path / "update.lock"
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    path.write_text(json.dumps({"pid": process.pid, "born": 1}), encoding="utf-8")
    assert lockfile.holder(path) is None
    # Номер занят другим процессом: время запуска не совпадает.
    path.write_text(json.dumps({"pid": os.getpid(), "born": 1}), encoding="utf-8")
    if os.name == "nt":
        assert lockfile.holder(path) is None
        with lockfile.locked(path):
            assert lockfile.holder(path) == os.getpid()


def test_process_check_does_not_signal_it():
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
    try:
        assert lockfile.process_started(process.pid) is not None
        assert process.poll() is None
    finally:
        process.kill()
        process.wait()


def test_cli_update_and_busy(config, capsys):
    base = ["--config", str(config.source)]
    assert main([*base, "update", "--dry-run", "--skip", "tag"]) == 0
    assert "DRY-RUN" in capsys.readouterr().out
    assert main([*base, "update", "--skip", "tag"]) == 0
    assert "Итог update" in capsys.readouterr().out
    with lockfile.locked(update.lock_path(config)):
        assert main([*base, "update"]) == 3
    # Модель не скачана: этап tag падает, код возврата не 0.
    assert main([*base, "update"]) == 1


def test_web_update_runs_process_and_ui_sees_changes(conn, config, root):
    scan(conn, config)
    app = server.create_app(config)
    headers = {"X-Gallery": "1"}
    with TestClient(app, base_url="http://127.0.0.1", headers=headers) as client:

        def total(**params) -> int:
            return client.get("/api/images", params=params).json()["total"]

        before = total(unlabeled=1)
        assert client.get("/api/update").json() == {"state": "idle"}
        save(sketch((333, 222)), root / "added.png")
        assert client.post("/api/update", headers={"X-Gallery": "0"}).status_code == 403
        assert client.post("/api/update").status_code == 202
        app.state.updates._process.wait(timeout=120)
        status = client.get("/api/update").json()
        # В тестах модели нет: этап tag падает, остальные проходят.
        assert status["state"] == "error"
        assert [s["name"] for s in status["steps"]] == list(STEPS)
        # Без разметки новая картинка видна только в своей категории.
        assert (total(), total(unlabeled=1)) == (0, before + 1)


def test_web_update_refused_while_locked(config):
    job = UpdateJob(config)
    with lockfile.locked(update.lock_path(config)):
        assert job.start() is False
        assert job.status()["state"] == "running"


def test_interrupted_update_is_reported(config):
    update.status_path(config).write_text(json.dumps({"state": "running"}), encoding="utf-8")
    assert UpdateJob(config).status()["state"] == "error"


def test_web_progress_counts_processed_images(conn, config):
    scan(conn, config)
    waiting = update.pending_count(conn, config, "thumbs")
    data = {"state": "running", "step": "thumbs", "pending_before": waiting, "target": 3}
    update.status_path(config).write_text(json.dumps(data), encoding="utf-8")
    for image in list(stages.pending(conn, "thumbs"))[:2]:
        stages.mark_done(conn, image, "thumbs")
    with lockfile.locked(update.lock_path(config)):
        assert UpdateJob(config).status()["done"] == 2
