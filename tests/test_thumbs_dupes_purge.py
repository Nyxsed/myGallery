import dataclasses
import os
from datetime import timedelta

import numpy as np
import pytest
from PIL import Image

from gallery import stages
from gallery.cli import main
from gallery.db import utcnow
from gallery.dupes import find_dupes, group_similar
from gallery.images import load_rgb, probe
from gallery.phash import hamming, phash
from gallery.purge import apply_purge, parse_age, plan_purge
from gallery.scan import scan
from gallery.thumbs import run_thumbs, thumb_path
from tests.conftest import write_config
from tests.fixtures import flat, noisy, save, sketch, transparent

NOW = timedelta(0)


def sha_of(conn, rel_path):
    return conn.execute(
        """SELECT i.id, i.sha256 FROM images i JOIN files f ON f.image_id = i.id
           WHERE f.rel_path = ?""",
        (rel_path,),
    ).fetchone()


def count(conn, sql):
    return conn.execute(f"SELECT COUNT(*) FROM {sql}").fetchone()[0]


def test_thumbs_create_and_idempotency(conn, config):
    scan(conn, config)
    assert len(list(stages.pending(conn, "thumbs"))) == 5  # битый файл не обрабатывается
    summary = run_thumbs(conn, config)
    assert (summary.created, summary.reused, summary.errors) == (5, 0, 0)
    path = thumb_path(config.thumbs_dir, sha_of(conn, "flat.png")["sha256"])
    with Image.open(path) as thumb:
        assert thumb.format == "WEBP"
        assert max(thumb.size) == config.thumb_size
    assert count(conn, "images WHERE phash IS NOT NULL") == 5
    again = run_thumbs(conn, config)
    assert (again.created, again.reused, again.errors) == (0, 0, 0)
    status = stages.status(conn)[0]
    assert (status.done, status.pending, status.errors) == (5, 0, 0)
    assert not list(config.thumbs_dir.rglob("*.tmp"))


def test_existing_thumb_is_not_regenerated(conn, config):
    scan(conn, config)
    run_thumbs(conn, config)
    path = thumb_path(config.thumbs_dir, sha_of(conn, "flat.png")["sha256"])
    before = path.stat().st_mtime_ns
    conn.execute("DELETE FROM stage_runs")
    summary = run_thumbs(conn, config)
    assert (summary.created, summary.reused) == (0, 5)
    assert path.stat().st_mtime_ns == before


def test_thumbs_limit_and_process_pool(conn, config):
    scan(conn, config)
    parallel = dataclasses.replace(config, workers=2)
    assert run_thumbs(conn, parallel, limit=2).created == 2
    assert run_thumbs(conn, parallel).created == 3


def test_truncated_file_is_recorded_and_retried(conn, config, root):
    path = save(noisy(seed=5), root / "cut.jpg")
    path.write_bytes(path.read_bytes()[: path.stat().st_size // 2])
    scan(conn, config)
    summary = run_thumbs(conn, config)
    assert (summary.created, summary.errors) == (5, 1)
    assert stages.status(conn)[0].errors == 1
    assert run_thumbs(conn, config).errors == 0  # без флага ошибки не повторяются
    assert run_thumbs(conn, config, retry_errors=True).errors == 1


def test_vanished_file_stays_pending(conn, config, root):
    scan(conn, config)
    content = (root / "flat.png").read_bytes()
    (root / "flat.png").unlink()  # удалён после scan, но до thumbs
    summary = run_thumbs(conn, config)
    assert (summary.created, summary.errors) == (4, 1)
    assert stages.status(conn)[0].errors == 0
    (root / "flat.png").write_bytes(content)
    assert run_thumbs(conn, config).created == 1


def test_transparency_is_white(tmp_path):
    image = load_rgb(save(transparent(), tmp_path / "t.png"))
    assert image.getpixel((0, 0)) == (255, 255, 255)
    assert image.getpixel((100, 100)) == (255, 0, 0)


def test_exif_orientation(tmp_path):
    exif = Image.Exif()
    exif[0x0112] = 6
    path = save(flat((400, 300)), tmp_path / "rotated.jpg", exif=exif)
    info = probe(path)
    assert (info.width, info.height) == (300, 400)
    assert load_rgb(path).size == (300, 400)


def test_animation_uses_first_frame(tmp_path):
    path = save(
        Image.new("RGB", (40, 40), "red"),
        tmp_path / "a.gif",
        save_all=True,
        append_images=[Image.new("RGB", (40, 40), "blue")],
    )
    assert probe(path).is_animated
    assert load_rgb(path).getpixel((5, 5)) == (255, 0, 0)


def test_phash_similarity():
    original = phash(flat())
    assert hamming(original, phash(flat().resize((200, 150)))) <= 6
    assert hamming(original, phash(noisy())) > 6
    assert hamming(original, phash(sketch())) > 6
    assert -(2**63) <= original < 2**63


def test_group_similar_across_blocks(monkeypatch):
    monkeypatch.setattr("gallery.dupes.BLOCK", 2)
    hashes = np.array([0, -1, 0b111, -2, 0x0F0F0F0F0F0F0F0F], dtype=np.int64)
    assert group_similar(hashes, 3) == [[0, 2], [1, 3]]
    assert group_similar(np.array([], dtype=np.int64), 3) == []


def test_find_dupes(conn, config, root):
    save(flat(), root / "flat copy.png")  # то же содержимое
    save(flat().resize((200, 150)), root / "flat small.png")
    scan(conn, config)
    run_thumbs(conn, config)
    groups = find_dupes(conn, 6)
    assert [len(g) for g in groups.exact] == [2]
    assert [len(g) for g in groups.similar] == [2]


def test_parse_age():
    assert parse_age("30d") == timedelta(days=30)
    with pytest.raises(ValueError):
        parse_age("30")


def test_purge_is_dry_by_default_and_respects_age(conn, config, root):
    scan(conn, config)
    run_thumbs(conn, config)
    image = sha_of(conn, "flat.png")
    path = thumb_path(config.thumbs_dir, image["sha256"])
    (root / "flat.png").unlink()
    scan(conn, config)
    assert not plan_purge(conn, timedelta(days=30)).delete
    plan = plan_purge(conn, NOW)
    assert [c.image_id for c in plan.delete] == [image["id"]]
    assert path.is_file() and count(conn, "images") == 6
    apply_purge(conn, config, plan)
    assert not path.exists() and count(conn, "images") == 5
    assert count(conn, "stage_runs") == 4


def test_purge_keeps_manual_data(conn, config, root):
    scan(conn, config)
    run_thumbs(conn, config)
    image = sha_of(conn, "flat.png")
    conn.execute("INSERT INTO ratings VALUES (?, 1, ?)", (image["id"], utcnow()))
    content = (root / "flat.png").read_bytes()
    (root / "flat.png").unlink()
    scan(conn, config)
    plan = plan_purge(conn, NOW)
    assert (len(plan.delete), len(plan.keep)) == (0, 1)
    apply_purge(conn, config, plan)
    assert count(conn, "ratings") == 1
    # Файл вернулся под другим именем: оценка на месте, превью делается заново.
    (root / "back.png").write_bytes(content)
    assert scan(conn, config).moved == 1
    assert list(stages.pending(conn, "thumbs")) == [image["id"]]
    assert run_thumbs(conn, config).created == 1
    (root / "back.png").unlink()
    scan(conn, config)
    apply_purge(conn, config, plan_purge(conn, NOW, include_manual=True))
    assert count(conn, "ratings") == 0 and count(conn, "images") == 5


def test_purge_skips_returned_file(conn, config, root):
    scan(conn, config)
    content = (root / "flat.png").read_bytes()
    (root / "flat.png").unlink()
    scan(conn, config)
    (root / "flat.png").write_bytes(content)
    assert not plan_purge(conn, NOW).delete


def test_purge_removes_orphans_and_stale_paths(conn, config, root):
    save(flat(), root / "flat copy.png")
    scan(conn, config)
    (root / "flat copy.png").unlink()
    save(sketch((500, 400)), root / "sketch.png")
    scan(conn, config)
    plan = plan_purge(conn, NOW)
    assert (len(plan.delete), len(plan.stale_paths)) == (1, 1)
    apply_purge(conn, config, plan)
    assert count(conn, "files") == 6 and count(conn, "images") == 6


def test_cli_end_to_end(tmp_path, root, capsys):
    path = str(write_config(tmp_path, root))
    for command in (["scan"], ["thumbs"], ["status"], ["dupes"], ["purge", "--older-than", "0d"]):
        assert main(["--config", path, *command]) == 0
    output = capsys.readouterr().out
    assert "new: 6" in output
    assert "created: 5" in output
    assert "Это только план" in output
    assert os.path.getsize(tmp_path / "data" / "logs" / "gallery.log") > 0


def test_cli_config_error(tmp_path, capsys):
    assert main(["--config", str(tmp_path / "none.toml"), "status"]) == 2
    assert "Конфиг не найден" in capsys.readouterr().err
