"""Экспорт и импорт sidecar-файлов."""

import hashlib
import json
import xml.etree.ElementTree as ET

import pytest

from gallery import export, sidecar_import, stages, userdata
from gallery.cli import main
from gallery.config import ConfigError, load_config
from gallery.db import connect
from gallery.difficulty_stage import store_rating
from gallery.export import ExportOptions, run_export
from gallery.scan import scan
from tests.conftest import write_config
from tests.fixtures import flat, save, sketch
from tests.test_query import TAGGER, auto, manual, names


def image_of(conn, rel_path: str) -> int:
    return conn.execute("SELECT image_id FROM files WHERE rel_path = ?", (rel_path,)).fetchone()[0]


def mark_tagged(conn, *images: int) -> None:
    for image in images:
        stages.mark_done(conn, image, "tag", stages.version_of("tag", TAGGER.model))


@pytest.fixture
def tagged(conn, config) -> dict[str, int]:
    scan(conn, config)
    found = {key: image_of(conn, rel) for key, rel in PATHS.items()}
    mark_tagged(conn, *found.values())
    auto(conn, found["sketch"], "1girl", 0.9)
    auto(conn, found["sketch"], "long_hair", 0.5)
    auto(conn, found["sketch"], "faint", 0.2)
    auto(conn, found["sketch"], "general", 0.9, category="rating")
    auto(conn, found["noisy"], "smile", 0.9)
    manual(conn, "manual_tags", found["sketch"], "мой_тег", "manual")
    return found


PATHS = {"sketch": "sketch.png", "noisy": "sub/noisy.jpg", "cyrillic": "Картинка с пробелом.png"}


def run(conn, config, fmt="txt", **options):
    return run_export(conn, config, ExportOptions(format=fmt, **options))


def originals(root) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in root.rglob("*")
        if p.is_file() and p.suffix in (".png", ".jpg")
    }


def subjects(path) -> list[str]:
    return sidecar_import.parse_xmp(path.read_bytes())


def rating_of(path) -> str | None:
    description = ET.fromstring(path.read_bytes()).find(f".//{{{export.NS_RDF}}}Description")
    return description.get(f"{{{export.NS_XMP}}}Rating")


def test_txt_mirror(conn, config, tagged, root, tmp_path):
    before = originals(root)
    out = tmp_path / "out"
    summary = run(conn, config, out=out)
    assert (summary.written, summary.not_tagged, summary.errors) == (3, 2, 0)
    assert (out / "sketch.txt").read_text(encoding="utf-8") == "1girl, long hair, мой тег"
    assert (out / "sub" / "noisy.txt").read_text(encoding="utf-8") == "smile"
    assert (out / "Картинка с пробелом.txt").read_text(encoding="utf-8") == ""
    assert originals(root) == before
    assert not list(root.rglob("*.txt"))


def test_default_folder_threshold_and_block(conn, config, tagged):
    manual(conn, "manual_tag_blocks", tagged["sketch"], "long_hair")
    run(conn, config, threshold=0.1)
    text = (config.data_dir / "export" / "txt" / "sketch.txt").read_text(encoding="utf-8")
    assert text == "1girl, faint, мой тег"
    with pytest.raises(ConfigError):
        run(conn, config, threshold=2)


def test_restricted_and_untagged_never_exported(conn, config, tagged, tmp_path):
    auto(conn, tagged["noisy"], "loli", 0.9)
    auto(conn, tagged["noisy"], "nude", 0.9)
    for fmt in export.FORMATS:
        out = tmp_path / fmt
        summary = run(conn, config, fmt, out=out)
        assert summary.written == 2
        assert not list(out.rglob("noisy*"))
        assert not list(out.rglob("flat*"))  # без разметки проверить исключение нельзя


def test_xmp_is_valid_and_has_rating(conn, config, tagged, tmp_path):
    manual(conn, "manual_tags", tagged["noisy"], 'a<b>&"c\x01', "manual")
    store_rating(conn, tagged["noisy"], 2)
    userdata.set_flags(conn, tagged["sketch"], {"stars": 5})
    out = tmp_path / "out"
    run(conn, config, "xmp", out=out)
    assert subjects(out / "sketch.png.xmp") == ["1girl", "long hair", "мой тег"]
    assert subjects(out / "sub" / "noisy.jpg.xmp") == ["smile", 'a<b>&"c']
    assert rating_of(out / "sketch.png.xmp") == "5"
    assert rating_of(out / "sub" / "noisy.jpg.xmp") is None  # сложность не пишется
    assert rating_of(out / "Картинка с пробелом.png.xmp") is None
    assert (out / "sketch.png.xmp").read_bytes().startswith(b"<?xpacket begin=")


def test_json_has_everything(conn, config, tagged, tmp_path):
    conn.execute("INSERT INTO metrics VALUES (?, 'edge_density', 0.5)", (tagged["sketch"],))
    collection = userdata.create_collection(conn, "Коллекция")
    userdata.add_to_collection(conn, collection, [tagged["sketch"]])
    run(conn, config, "json", out=tmp_path / "out")
    data = json.loads((tmp_path / "out" / "sketch.png.json").read_text(encoding="utf-8"))
    assert data["path"] == "sketch.png"
    assert data["metrics"] == {"edge_density": 0.5}
    assert data["collections"] == ["Коллекция"]
    assert data["difficulty"] is None
    assert {"name": "1girl", "category": "general", "score": 0.9, "source": "auto"} in data["tags"]


def test_only_changed(conn, config, tagged, tmp_path):
    out = tmp_path / "out"
    assert run(conn, config, out=out, only_changed=True).written == 3
    again = run(conn, config, out=out, only_changed=True)
    assert (again.written, again.unchanged) == (0, 3)
    manual(conn, "manual_tags", tagged["noisy"], "new_one", "manual")
    changed = run(conn, config, out=out, only_changed=True)
    assert (changed.written, changed.unchanged) == (1, 2)
    (out / "sketch.txt").unlink()
    assert run(conn, config, out=out, only_changed=True).written == 1


def test_foreign_and_edited_files_are_kept(conn, config, tagged, tmp_path):
    out = tmp_path / "out"
    save_text(out / "sketch.png.xmp", "<foreign/>")
    first = run(conn, config, "xmp", out=out)
    assert (first.written, first.foreign) == (2, 1)
    assert (out / "sketch.png.xmp").read_text(encoding="utf-8") == "<foreign/>"
    save_text(out / "sub" / "noisy.jpg.xmp", "<edited-elsewhere/>")
    manual(conn, "manual_tags", tagged["noisy"], "new_one", "manual")
    second = run(conn, config, "xmp", out=out)
    assert second.foreign == 2
    assert (out / "sub" / "noisy.jpg.xmp").read_text(encoding="utf-8") == "<edited-elsewhere/>"
    forced = run(conn, config, "xmp", out=out, overwrite=True)
    assert (forced.written, forced.foreign) == (3, 0)


def save_text(path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_next_to_originals_only_with_flag(conn, config, tagged, root):
    before = originals(root)
    with pytest.raises(ConfigError):
        run(conn, config, out=root / "export")
    with pytest.raises(ConfigError):
        run(conn, config, out=root.parent)
    with pytest.raises(ConfigError):
        run(conn, config, out=root, next_to_originals=True)
    assert not list(root.rglob("*.txt"))
    assert run(conn, config, next_to_originals=True).written == 3
    assert (root / "sketch.txt").is_file()
    assert originals(root) == before
    assert not list(root.rglob("*.gallery-tmp"))


def test_dry_run_and_limit(conn, config, tagged, tmp_path):
    assert run(conn, config, out=tmp_path / "out", dry_run=True).written == 3
    assert not (tmp_path / "out").exists()
    assert not (config.data_dir / "export_manifest.json").exists()
    assert run(conn, config, out=tmp_path / "out", limit=1).written == 1


def test_same_name_conflict_for_txt(conn, config, tagged, root, tmp_path):
    save(flat((120, 90)), root / "sketch.jpg")
    scan(conn, config)
    mark_tagged(conn, image_of(conn, "sketch.jpg"))
    summary = run(conn, config, out=tmp_path / "txt")
    assert summary.conflicts == 1
    assert run(conn, config, "xmp", out=tmp_path / "xmp").conflicts == 0


def test_two_roots_get_separate_folders(tmp_path):
    first, second = tmp_path / "a" / "img", tmp_path / "b" / "img"
    save(sketch(), first / "one.png")
    save(flat(), second / "one.png")
    path = write_config(tmp_path, first)
    text = path.read_text(encoding="utf-8").replace(
        f'roots = ["{first.as_posix()}"]',
        f'roots = ["{first.as_posix()}", "{second.as_posix()}"]',
    )
    path.write_text(text, encoding="utf-8")
    config = load_config(path)
    conn = connect(config.db_path)
    scan(conn, config)
    mark_tagged(conn, *stages.active(conn))
    assert run(conn, config, out=tmp_path / "out").written == 2
    assert (tmp_path / "out" / "img" / "one.txt").is_file()
    assert (tmp_path / "out" / "img_2" / "one.txt").is_file()
    conn.close()


def test_import_takes_only_new_tags(conn, config, tagged, tmp_path):
    out = tmp_path / "out"
    run(conn, config, "xmp", out=out, threshold=0.1)
    # Наш нетронутый экспорт (даже с низким порогом) ничего не добавляет.
    assert sidecar_import.plan_import(conn, config, "xmp", out).total == 0

    manual(conn, "manual_tag_blocks", tagged["noisy"], "smile")
    edited = export.render_xmp(["smile", "From DigiKam", "explicit", "a|b", "faint"], None)
    (out / "sub" / "noisy.jpg.xmp").write_bytes(edited)
    plan = sidecar_import.plan_import(conn, config, "xmp", out)
    # smile заблокирован, faint мы выгружали в другой файл, но не в этот.
    assert plan.tags == {tagged["noisy"]: ["from_digikam", "faint"]}
    assert plan.invalid == 1
    assert names(conn, tagged["noisy"]) == []  # план ничего не записывает
    sidecar_import.apply_import(conn, plan)
    assert sorted(names(conn, tagged["noisy"])) == ["faint", "from_digikam"]
    assert sidecar_import.plan_import(conn, config, "xmp", out).total == 0


def test_import_next_to_originals(conn, config, tagged, root):
    save_text(root / "sketch.xmp", export.render_xmp(["from_xnview"], None).decode("utf-8"))
    save_text(root / "sub" / "noisy.jpg.xmp", "<broken")
    plan = sidecar_import.plan_import(conn, config, "xmp")
    assert plan.tags == {tagged["sketch"]: ["from_xnview"]}
    assert plan.errors == 1


def test_import_txt_and_ambiguous_name(conn, config, tagged, root):
    save_text(root / "sketch.txt", "1girl, blue eyes, name \\(artist\\)")
    plan = sidecar_import.plan_import(conn, config, "txt")
    assert plan.tags == {tagged["sketch"]: ["blue_eyes", "name_(artist)"]}
    save(flat((120, 90)), root / "sketch.jpg")
    scan(conn, config)
    mark_tagged(conn, image_of(conn, "sketch.jpg"))
    plan = sidecar_import.plan_import(conn, config, "txt")
    assert (plan.total, plan.ambiguous) == (0, 1)


def test_cli_export_and_import(conn, config, tagged, root, capsys):
    base = ["--config", str(config.source)]
    assert main([*base, "export-sidecars", "--format", "xmp", "--limit", "2"]) == 0
    assert "written: 2" in capsys.readouterr().out
    save_text(root / "sketch.txt", "from_cli")
    assert main([*base, "import-sidecars", "--format", "txt"]) == 0
    assert "только план" in capsys.readouterr().out
    assert "from_cli" not in names(conn, tagged["sketch"])
    assert main([*base, "import-sidecars", "--format", "txt", "--yes"]) == 0
    assert "from_cli" in names(conn, tagged["sketch"])
    assert list(config.backups_dir.glob("gallery_*.sqlite"))
