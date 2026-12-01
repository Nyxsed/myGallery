"""Импорт тегов из sidecar-файлов как ручных. Без apply — только план.

Добавляются лишь новые теги: не те, что уже видны у картинки, не заблокированные
пользователем и не те, что мы сами выгрузили в этот файл. Удаления тегов не переносятся.
Сами sidecar-файлы только читаются.
"""

import logging
import sqlite3
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from gallery import export, query, userdata
from gallery.config import Config, ConfigError, require_roots
from gallery.db import transaction

log = logging.getLogger(__name__)

FORMATS = ("txt", "xmp")
MAX_SIZE = 1_000_000  # байт: sidecar с тегами намного меньше


@dataclass
class ImportPlan:
    tags: dict[int, list[str]] = field(default_factory=dict)  # image_id → новые теги
    paths: dict[int, str] = field(default_factory=dict)
    files: int = 0  # прочитано sidecar-файлов
    ambiguous: int = 0  # один файл подходит двум картинкам
    invalid: int = 0  # недопустимые имена тегов
    errors: int = 0

    @property
    def total(self) -> int:
        return sum(len(names) for names in self.tags.values())


def parse_txt(data: bytes) -> list[str]:
    text = data.decode("utf-8-sig").replace("\\(", "(").replace("\\)", ")")
    return [part.strip() for part in text.replace("\n", ",").split(",") if part.strip()]


def parse_xmp(data: bytes) -> list[str]:
    root = ET.fromstring(data)
    found = []
    for subject in root.iter(f"{{{export.NS_DC}}}subject"):
        found += [li.text.strip() for li in subject.iter(f"{{{export.NS_RDF}}}li") if li.text]
    return [name for name in found if name]


def plan_import(
    conn: sqlite3.Connection, config: Config, fmt: str, folder: Path | None = None
) -> ImportPlan:
    """folder — папка-зеркало; без неё файлы ищутся рядом с оригиналами."""
    require_roots(config.roots)
    if folder is not None and not folder.is_dir():
        raise ConfigError(f"--from: папка не найдена: {folder}")
    sources, _ = export.exportable(conn, config)
    manifest = export.Manifest(config.data_dir / "export_manifest.json")
    folders = export.mirror_folders(config.roots)
    plan = ImportPlan()
    found = _find_files(sources, fmt, folder, folders, plan)
    for image_id, files in found.items():
        _plan_image(conn, config, fmt, image_id, files, manifest, plan)
    return plan


def apply_import(conn: sqlite3.Connection, plan: ImportPlan) -> None:
    with transaction(conn):
        for image_id, names in plan.tags.items():
            for name in names:
                userdata.add_tag(conn, image_id, name)


def _find_files(
    sources: list[export.Source],
    fmt: str,
    folder: Path | None,
    folders: dict[str, str],
    plan: ImportPlan,
) -> dict[int, list[tuple[Path, export.Source]]]:
    """image_id → найденные sidecar-файлы. Файл, подходящий двум картинкам, пропускается."""
    owners: dict[str, dict[int, tuple[Path, export.Source]]] = {}
    for source in sources:
        if folder is None:
            base = Path(source.root)
        elif source.root.lower() in folders:
            base = folder / folders[source.root.lower()]
        else:
            continue
        path = _existing(base, source.rel_path, fmt)
        if path is not None:
            key = path.as_posix().lower()
            owners.setdefault(key, {})[source.image_id] = (path, source)
    result: dict[int, list[tuple[Path, export.Source]]] = {}
    for claimants in owners.values():
        if len(claimants) > 1:
            plan.ambiguous += 1
            continue
        ((image_id, pair),) = claimants.items()
        result.setdefault(image_id, []).append(pair)
    return result


def _existing(base: Path, rel_path: str, fmt: str) -> Path | None:
    names = [export.sidecar_name(rel_path, fmt)]
    if fmt == "xmp":  # часть программ называет файл без расширения картинки
        names.append(str(Path(rel_path).with_suffix(".xmp").as_posix()))
    return next((base / n for n in names if (base / n).is_file()), None)


def _plan_image(
    conn: sqlite3.Connection,
    config: Config,
    fmt: str,
    image_id: int,
    files: list[tuple[Path, export.Source]],
    manifest: export.Manifest,
    plan: ImportPlan,
) -> None:
    read: list[str] = []
    exported: set[str] = set()
    for path, _ in files:
        try:
            if path.stat().st_size > MAX_SIZE:
                raise ValueError("слишком большой файл")
            data = path.read_bytes()
            read += parse_txt(data) if fmt == "txt" else parse_xmp(data)
        except (OSError, ValueError, ET.ParseError) as error:
            plan.errors += 1
            log.error("import: %s: %s", path.as_posix(), error)
            continue
        plan.files += 1
        exported |= set((manifest.get(path.as_posix().lower()) or {}).get("tags", []))
    new = _new_tags(conn, config, image_id, read, exported, plan)
    if new:
        plan.tags[image_id] = new
        plan.paths[image_id] = f"{files[0][1].root}/{files[0][1].rel_path}"


def _new_tags(
    conn: sqlite3.Connection,
    config: Config,
    image_id: int,
    read: list[str],
    exported: set[str],
    plan: ImportPlan,
) -> list[str]:
    if not read:
        return []
    skip = {t.name for t in query.effective_tags(conn, config.tagger, image_id)}
    skip |= set(userdata.blocked_tags(conn, image_id)) | exported
    result = []
    for text in read:
        try:
            name = userdata.normalize_tag(text)
        except userdata.InvalidInput:
            # Оценки возраста из чужих файлов не берём молча; прочее считаем ошибкой имени.
            if "_".join(text.lower().split()) not in userdata.RATING_NAMES:
                plan.invalid += 1
            continue
        if name not in skip and name not in result:
            result.append(name)
    return result


def tag_frequency(plan: ImportPlan, count: int = 20) -> list[tuple[str, int]]:
    return Counter(n for names in plan.tags.values() for n in names).most_common(count)
