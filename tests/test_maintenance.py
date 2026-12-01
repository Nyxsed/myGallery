"""Бэкап, doctor, vacuum и устойчивость инкрементального скана."""

import sqlite3

from gallery import stages
from gallery.backup import backup_database
from gallery.cli import main
from gallery.config import load_config
from gallery.db import connect
from gallery.doctor import apply_fix, diagnose, vacuum
from gallery.scan import scan
from gallery.thumbs import run_thumbs, thumb_path
from tests.conftest import write_config
from tests.fixtures import flat, save
from tests.test_query import manual


def count(conn, sql: str) -> int:
    return conn.execute(sql).fetchone()[0]


def sha_of(conn, image: int) -> str:
    return conn.execute("SELECT sha256 FROM images WHERE id = ?", (image,)).fetchone()[0]


def test_backup_is_complete_and_rotated(conn, config):
    scan(conn, config)
    config.backups_dir.mkdir(parents=True)
    own = config.backups_dir / "gallery_before_experiment.sqlite"
    own.write_bytes(b"mine")
    results = [backup_database(config, keep=3) for _ in range(5)]
    left = sorted(p.name for p in config.backups_dir.iterdir())
    assert left == sorted([own.name, *(r.path.name for r in results[-3:])])
    assert results[-1].removed == (results[1].path.name,)
    copy = sqlite3.connect(results[-1].path)
    assert copy.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 6
    assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    copy.close()


def test_backup_while_database_is_in_use(conn, config):
    scan(conn, config)
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("DELETE FROM files")
    try:
        copy = sqlite3.connect(backup_database(config).path)
        assert copy.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 6
        copy.close()
    finally:
        conn.execute("ROLLBACK")


def test_doctor_finds_and_fixes(conn, config):
    scan(conn, config)
    run_thumbs(conn, config)
    images = list(stages.active(conn))
    manual(conn, "manual_tags", images[0], "keep_me")
    thumb_path(config.thumbs_dir, sha_of(conn, images[0])).unlink()
    orphan = thumb_path(config.thumbs_dir, "ab" * 32)
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_bytes(b"x")
    unknown = orphan.with_name("notes.txt")
    unknown.write_bytes(b"x")
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("INSERT INTO metrics VALUES (9999, 'x', 1)")
    conn.execute("PRAGMA foreign_keys=ON")

    report = diagnose(conn, config)
    assert report.integrity == []
    assert report.missing_thumbs == [images[0]]
    assert report.orphan_thumbs == [orphan]
    assert report.orphan_rows == {"metrics": 1}
    assert len(report.broken) == 1 and "broken.jpg" in report.broken[0][0]
    assert orphan.exists()  # проверка ничего не меняет

    fixed = apply_fix(conn, report)
    assert (fixed.queued_thumbs, fixed.removed_files, fixed.removed_rows) == (1, 1, 1)
    assert not orphan.exists() and unknown.exists()
    assert list(stages.pending(conn, "thumbs")) == [images[0]]
    assert count(conn, "SELECT COUNT(*) FROM manual_tags") == 1
    run_thumbs(conn, config)
    after = diagnose(conn, config)
    assert (after.missing_thumbs, after.orphan_thumbs, after.orphan_rows) == ([], [], {})


def test_vacuum(conn, config):
    scan(conn, config)
    conn.execute("CREATE TABLE filler (data BLOB)")
    conn.execute("INSERT INTO filler VALUES (zeroblob(3000000))")
    conn.execute("DROP TABLE filler")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before, after = vacuum(conn, config)
    assert after < before
    assert count(conn, "SELECT COUNT(*) FROM images") == 6


def test_cli_maintenance(config, capsys):
    base = ["--config", str(config.source)]
    for command in (["scan"], ["backup"], ["doctor"], ["doctor", "--fix"], ["vacuum"]):
        assert main([*base, *command]) == 0, command
    assert "integrity_check: ok" in capsys.readouterr().out


# ---------- инкрементальность ----------


def test_renamed_root_is_a_move(conn, config, root, tmp_path):
    scan(conn, config)
    image = count(conn, "SELECT image_id FROM files WHERE rel_path = 'sketch.png'")
    manual(conn, "manual_tags", image, "mine")
    renamed = root.rename(tmp_path / "pictures")
    new_config = load_config(write_config(tmp_path, renamed))
    summary = scan(conn, new_config)
    assert (summary.moved, summary.copied, summary.new, summary.missing) == (6, 0, 0, 0)
    assert count(conn, "SELECT COUNT(*) FROM files") == 6
    row = conn.execute("SELECT root FROM files WHERE image_id = ?", (image,)).fetchone()
    assert row[0] == renamed.as_posix()


def test_root_removed_from_config_is_marked_missing(conn, config, root, tmp_path):
    scan(conn, config)
    other = tmp_path / "other"
    save(flat((77, 55)), other / "only.png")
    changed = load_config(write_config(tmp_path, other))
    summary = scan(conn, changed)
    assert (summary.new, summary.missing) == (1, 6)
    assert count(conn, "SELECT COUNT(*) FROM files WHERE missing_since IS NULL") == 1
    back = scan(conn, load_config(write_config(tmp_path, root)))
    assert (back.restored, back.missing) == (6, 1)


def test_partial_scan_keeps_other_roots(conn, config, tmp_path):
    scan(conn, config)
    other = tmp_path / "other"
    save(flat((77, 55)), other / "only.png")
    changed = load_config(write_config(tmp_path, other))
    assert scan(conn, changed, limit=1).missing == 0
    assert scan(conn, changed, root=str(other)).missing == 0


def test_case_only_rename_keeps_one_record(conn, config, root):
    scan(conn, config)
    (root / "sketch.png").rename(root / "Sketch.PNG")
    (root / "sub").rename(root / "Sub")
    summary = scan(conn, config)
    assert (summary.unchanged, summary.new, summary.missing) == (6, 0, 0)
    paths = {row[0] for row in conn.execute("SELECT rel_path FROM files")}
    assert {"Sketch.PNG", "Sub/noisy.jpg"} <= paths
    assert len(paths) == 6


def test_connect_after_maintenance(config):
    connect(config.db_path).close()
    assert main(["--config", str(config.source), "status"]) == 0
