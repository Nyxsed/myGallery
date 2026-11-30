import dataclasses
import shutil

from gallery.db import utcnow
from gallery.scan import scan
from gallery.walk import compile_globs, walk
from tests.fixtures import noisy, save, sketch


def image_of(conn, rel_path):
    row = conn.execute("SELECT image_id FROM files WHERE rel_path = ?", (rel_path,)).fetchone()
    return None if row is None else row[0]


def add_manual_tag(conn, image_id):
    conn.execute("INSERT INTO tags (id, name, category) VALUES (1, 'ref', 'manual')")
    conn.execute("INSERT INTO manual_tags VALUES (?, 1, ?)", (image_id, utcnow()))


def snapshot(conn):
    query = "SELECT image_id, rel_path, size, mtime_ns, missing_since FROM files ORDER BY rel_path"
    return [tuple(r) for r in conn.execute(query)]


def count(conn, sql):
    return conn.execute(f"SELECT COUNT(*) FROM {sql}").fetchone()[0]


def test_first_scan_and_idempotency(conn, config):
    first = scan(conn, config)
    assert (first.new, first.errors) == (6, 1)
    broken = conn.execute("SELECT error FROM images WHERE status = 'error'").fetchone()
    assert broken["error"]
    before = snapshot(conn)
    second = scan(conn, config)
    assert second.unchanged == 6
    changes = (second.new, second.moved, second.modified, second.missing, second.errors)
    assert changes == (0, 0, 0, 0, 0)
    assert snapshot(conn) == before


def test_unchanged_files_are_not_rehashed(conn, config, monkeypatch):
    scan(conn, config)
    monkeypatch.setattr("gallery.scan.hash_file", lambda path: 1 / 0)
    assert scan(conn, config).unchanged == 6


def test_rename_and_move_keep_data(conn, config, root):
    scan(conn, config)
    image_id = image_of(conn, "flat.png")
    add_manual_tag(conn, image_id)
    (root / "moved").mkdir()
    (root / "flat.png").rename(root / "moved" / "новое имя.png")
    summary = scan(conn, config)
    assert (summary.moved, summary.new, summary.missing) == (1, 0, 0)
    assert image_of(conn, "moved/новое имя.png") == image_id
    assert image_of(conn, "flat.png") is None
    assert conn.execute("SELECT image_id FROM manual_tags").fetchone()[0] == image_id


def test_case_only_rename_keeps_one_row(conn, config, root):
    scan(conn, config)
    (root / "Картинка с пробелом.png").rename(root / "КАРТИНКА с пробелом.png")
    summary = scan(conn, config)
    assert (summary.new, summary.missing, summary.copied) == (0, 0, 0)
    assert image_of(conn, "КАРТИНКА с пробелом.png") is not None
    assert count(conn, "files") == 6


def test_delete_then_restore(conn, config, root, tmp_path):
    scan(conn, config)
    backup = tmp_path / "backup.png"
    shutil.move(root / "sketch.png", backup)
    assert scan(conn, config).missing == 1
    assert scan(conn, config).missing == 0
    shutil.move(backup, root / "sketch.png")
    summary = scan(conn, config)
    assert (summary.restored, summary.new) == (1, 0)
    assert count(conn, "files WHERE missing_since IS NOT NULL") == 0


def test_changed_content_is_a_new_image(conn, config, root):
    scan(conn, config)
    old_id = image_of(conn, "sketch.png")
    save(sketch((500, 400)), root / "sketch.png")
    summary = scan(conn, config)
    assert (summary.modified, summary.new) == (1, 0)
    assert image_of(conn, "sketch.png") != old_id
    orphan = conn.execute("SELECT orphaned_since FROM images WHERE id = ?", (old_id,)).fetchone()
    assert orphan[0] is not None


def test_copy_shares_image(conn, config, root):
    scan(conn, config)
    shutil.copy(root / "flat.png", root / "flat copy.png")
    summary = scan(conn, config)
    assert (summary.copied, summary.new, summary.moved) == (1, 0, 0)
    assert image_of(conn, "flat copy.png") == image_of(conn, "flat.png")


def test_limit_and_root_do_not_mark_outside_missing(conn, config, root):
    scan(conn, config)
    (root / "sketch.png").unlink()
    assert scan(conn, config, limit=2).missing == 0
    assert scan(conn, config, root=str(root / "sub")).missing == 0
    (root / "sub" / "noisy.jpg").unlink()
    assert scan(conn, config, root=str(root / "sub")).missing == 1
    assert scan(conn, config).missing == 1


def test_limit_is_stable(conn, config):
    assert scan(conn, config, limit=3).new == 3
    again = scan(conn, config, limit=3)
    assert (again.new, again.modified, again.unchanged) == (0, 0, 3)


def test_dry_run_changes_nothing(conn, config):
    assert scan(conn, config, dry_run=True).new == 6
    for table in ("images", "files", "scans"):
        assert count(conn, table) == 0


def test_read_error_does_not_mark_missing(conn, config, root, monkeypatch):
    scan(conn, config)
    save(noisy(seed=9), root / "sub" / "noisy.jpg")

    def fail(path):
        raise PermissionError("занят")

    monkeypatch.setattr("gallery.scan.hash_file", fail)
    summary = scan(conn, config)
    assert (summary.errors, summary.missing) == (1, 0)


def test_unreadable_dir_does_not_mark_missing(conn, config, monkeypatch):
    scan(conn, config)

    def walk_without_sub(*args):
        result = walk(*args)
        result.files = [f for f in result.files if not f.rel_path.startswith("sub/")]
        result.unreadable.append("sub")
        return result

    monkeypatch.setattr("gallery.scan.walk", walk_without_sub)
    assert scan(conn, config).missing == 0


def test_excludes_and_extensions(config, root):
    save(sketch(), root / ".thumbnails" / "t.png")
    save(sketch(), root / "sub" / ".thumbnails" / "t.png")
    (root / "download.jpg.part").write_bytes(b"")
    result = walk(root.as_posix(), "", config.extensions, compile_globs(config.exclude_globs))
    assert len(result.files) == 6


def test_scan_never_touches_originals(conn, config, root):
    def state():
        return {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}

    before = state()
    scan(conn, dataclasses.replace(config, workers=4))
    assert state() == before
