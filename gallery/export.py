"""Экспорт тегов в sidecar-файлы: txt (датасеты LoRA), xmp (digiKam, XnView MP), json.

Выгружаются только картинки с разметкой модели из конфига, прошедшие query.restricted_ids:
без разметки нельзя проверить исключение из выдачи.

Существующий файл перезаписывается, только если мы сами записали его в этом виде (хеш есть
в манифесте). Чужие и изменённые в другой программе файлы остаются, пока нет overwrite.
"""

import hashlib
import json
import logging
import os
import sqlite3
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

from tqdm import tqdm

from gallery import query, stages
from gallery.config import Config, ConfigError, TaggerConfig, is_inside, require_roots
from gallery.db import utcnow
from gallery.files import write_atomic

log = logging.getLogger(__name__)

FORMATS = ("txt", "xmp", "json")
SAVE_EVERY = 500
FAVORITE_STARS = 5

NS_X = "adobe:ns:meta/"
NS_RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
NS_DC = "http://purl.org/dc/elements/1.1/"
NS_XMP = "http://ns.adobe.com/xap/1.0/"
for _prefix, _uri in (("x", NS_X), ("rdf", NS_RDF), ("dc", NS_DC), ("xmp", NS_XMP)):
    ET.register_namespace(_prefix, _uri)


@dataclass(frozen=True)
class ExportOptions:
    format: str
    out: Path | None = None  # папка-зеркало; по умолчанию data_dir/export/<формат>
    next_to_originals: bool = False
    threshold: float | None = None  # порог общих тегов вместо указанного в конфиге
    only_changed: bool = False
    overwrite: bool = False
    dry_run: bool = False
    limit: int | None = None  # не больше N картинок


@dataclass
class ExportSummary:
    written: int = 0
    unchanged: int = 0
    foreign: int = 0  # чужой или изменённый файл: не тронут
    conflicts: int = 0  # две картинки претендуют на одно имя sidecar
    errors: int = 0
    not_tagged: int = 0  # картинки без разметки не выгружаются


@dataclass(frozen=True)
class Source:
    image_id: int
    root: str
    rel_path: str


def exportable(conn: sqlite3.Connection, config: Config) -> tuple[list[Source], int]:
    """Пути картинок, которые можно выгружать, по алфавиту; ещё — число неразмеченных."""
    allowed = set(stages.active(conn)) - query.restricted_ids(conn)
    version = stages.version_of("tag", config.tagger.model)
    tagged = {
        row[0]
        for row in conn.execute(
            """SELECT image_id FROM stage_runs
               WHERE stage = 'tag' AND version = ? AND error IS NULL""",
            (version,),
        )
    }
    rows = conn.execute(
        """SELECT image_id, root, rel_path FROM files
           WHERE missing_since IS NULL ORDER BY path_key"""
    )
    ready = allowed & tagged
    sources = [Source(*row) for row in rows if row["image_id"] in ready]
    return sources, len(allowed - tagged)


def sidecar_name(rel_path: str, fmt: str) -> str:
    """txt — «имя.txt», как ждут тренировочные скрипты; xmp и json — «имя.jpg.xmp»."""
    if fmt == "txt":
        return str(PurePosixPath(rel_path).with_suffix(".txt"))
    return f"{rel_path}.{fmt}"


def mirror_folders(roots: tuple[str, ...]) -> dict[str, str]:
    """Корень (в нижнем регистре) → подпапка зеркала. При одном корне подпапки нет."""
    if len(roots) == 1:
        return {roots[0].lower(): ""}
    result: dict[str, str] = {}
    for number, root in enumerate(roots, start=1):
        name = root.rstrip("/").rsplit("/", 1)[-1].replace(":", "") or "root"
        taken = {value.lower() for value in result.values()}
        result[root.lower()] = f"{name}_{number}" if name.lower() in taken else name
    return result


def output_dir(config: Config, options: ExportOptions) -> Path | None:
    """Папка-зеркало или None, если пишем рядом с оригиналами."""
    if options.next_to_originals:
        if options.out is not None:
            raise ConfigError("--out и --next-to-originals вместе не используются")
        return None
    out = (options.out or config.data_dir / "export" / options.format).absolute()
    real = Path(os.path.realpath(out)).as_posix()
    for root in config.roots:
        target = Path(os.path.realpath(root)).as_posix()
        if is_inside(real, target) or is_inside(target, real):
            raise ConfigError(
                "--out пересекается с папкой картинок. Рядом с оригиналами пишет только "
                "--next-to-originals"
            )
    return out


def run_export(
    conn: sqlite3.Connection, config: Config, options: ExportOptions, progress: bool = False
) -> ExportSummary:
    require_roots(config.roots)
    out = output_dir(config, options)
    tagger = config.tagger
    if options.threshold is not None:
        if not 0 <= options.threshold <= 1:
            raise ConfigError("--threshold: число от 0 до 1")
        tagger = replace(tagger, default_threshold=options.threshold)
    sources, not_tagged = exportable(conn, config)
    summary = ExportSummary(not_tagged=not_tagged)
    chosen = _limited(sources, options.limit)
    manifest = Manifest(config.data_dir / "export_manifest.json")
    claimed: set[str] = set()
    folders = mirror_folders(config.roots)
    render = _renderer(conn, tagger, options.format)
    bar = tqdm(chosen, desc="export", unit="файл", disable=not progress)
    try:
        for number, source in enumerate(bar, start=1):
            target = _target(out, folders, source, options.format)
            if target is None or target.suffix.lower() in config.extensions:
                summary.errors += 1
                log.error("export: нет имени для %s/%s", source.root, source.rel_path)
                continue
            key = target.as_posix().lower()
            if key in claimed:
                summary.conflicts += 1
                log.warning("export: %s уже занят другой картинкой", target.as_posix())
                continue
            claimed.add(key)
            _export_one(render, source, target, key, options, manifest, summary)
            if number % SAVE_EVERY == 0 and not options.dry_run:
                manifest.save()
    finally:
        if not options.dry_run:
            manifest.save()
    return summary


def _limited(sources: list[Source], limit: int | None) -> list[Source]:
    if limit is None:
        return sources
    first = set(list(dict.fromkeys(s.image_id for s in sources))[:limit])
    return [s for s in sources if s.image_id in first]


def _target(out: Path | None, folders: dict[str, str], source: Source, fmt: str) -> Path | None:
    if out is None:
        return Path(source.root) / sidecar_name(source.rel_path, fmt)
    folder = folders.get(source.root.lower())
    if folder is None:  # путь вне нынешних roots: запусти scan
        return None
    return out / folder / sidecar_name(source.rel_path, fmt)


def _export_one(
    render: Callable[[Source], tuple[bytes, list[str]]],
    source: Source,
    target: Path,
    key: str,
    options: ExportOptions,
    manifest: "Manifest",
    summary: ExportSummary,
) -> None:
    try:
        data, tags = render(source)
        digest = content_hash(data)
        current = content_hash(target.read_bytes()) if target.is_file() else None
        known = manifest.get(key)
        ours = current is not None and known is not None and known["hash"] == current
        if current is not None and current != digest and not ours and not options.overwrite:
            summary.foreign += 1
            log.warning("export: %s не перезаписан (чужой или изменён)", target.as_posix())
            return
        if current == digest and (options.only_changed or not ours):
            # Совпадающий чужой файл не присваиваем: манифест помнит только своё.
            summary.unchanged += 1
            return
        if not options.dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(target, data)
            manifest.set(key, {"hash": digest, "at": utcnow(), "tags": tags})
        summary.written += 1
    except OSError as error:  # ошибка на файле не должна ронять прогон
        summary.errors += 1
        log.error("export: %s: %s", target.as_posix(), error)


def content_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Manifest:
    """Что и когда выгружено: путь sidecar → хеш содержимого, время и теги."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.entries: dict[str, dict] = {}
        self._changed = False
        if path.is_file():
            try:
                self.entries = dict(json.loads(path.read_text(encoding="utf-8"))["files"])
            except (OSError, ValueError, KeyError, TypeError) as error:
                # Без манифеста все файлы считаются чужими: это безопасно, но неудобно.
                raise ConfigError(f"Не удалось прочитать {path.as_posix()}: {error}") from error

    def get(self, key: str) -> dict | None:
        return self.entries.get(key)

    def set(self, key: str, entry: dict) -> None:
        self.entries[key] = entry
        self._changed = True

    def save(self) -> None:
        if not self._changed:
            return
        payload = json.dumps({"files": self.entries}, ensure_ascii=False)
        write_atomic(self.path, payload.encode("utf-8"))
        self._changed = False


# ---------- содержимое ----------


def _renderer(
    conn: sqlite3.Connection, tagger: TaggerConfig, fmt: str
) -> Callable[[Source], tuple[bytes, list[str]]]:
    """Возвращает функцию: картинка → (содержимое sidecar, выгруженные имена тегов)."""

    def render(source: Source) -> tuple[bytes, list[str]]:
        tags = query.effective_tags(conn, tagger, source.image_id)
        names = [t.name for t in tags if t.category != "rating"]
        if fmt == "txt":
            return render_txt(names), names
        if fmt == "xmp":
            return render_xmp(names, _stars(conn, source.image_id)), names
        return render_json(_details(conn, source, tags)), names

    return render


def render_txt(names: list[str]) -> bytes:
    return ", ".join(query.display_name(n) for n in names).encode("utf-8")


def render_xmp(names: list[str], stars: int | None) -> bytes:
    meta = ET.Element(f"{{{NS_X}}}xmpmeta")
    rdf = ET.SubElement(meta, f"{{{NS_RDF}}}RDF")
    description = ET.SubElement(rdf, f"{{{NS_RDF}}}Description", {f"{{{NS_RDF}}}about": ""})
    if stars is not None:
        description.set(f"{{{NS_XMP}}}Rating", str(stars))
    if names:
        subject = ET.SubElement(description, f"{{{NS_DC}}}subject")
        bag = ET.SubElement(subject, f"{{{NS_RDF}}}Bag")
        for name in names:
            ET.SubElement(bag, f"{{{NS_RDF}}}li").text = _xml_text(query.display_name(name))
    ET.indent(meta, space=" ")
    body = ET.tostring(meta, encoding="unicode")
    packet = f'<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>\n{body}\n<?xpacket end="w"?>\n'
    return packet.encode("utf-8")


def _xml_text(text: str) -> str:
    """Убирает символы, недопустимые в XML 1.0."""
    return "".join(c for c in text if c >= " " and not "\ud800" <= c <= "\udfff" and c < "￾")


def _stars(conn: sqlite3.Connection, image_id: int) -> int | None:
    """xmp:Rating: избранное — 5 звёзд, иначе моя оценка сложности 1–3."""
    flag = conn.execute(
        "SELECT favorite FROM image_flags WHERE image_id = ?", (image_id,)
    ).fetchone()
    if flag and flag[0]:
        return FAVORITE_STARS
    rating = conn.execute("SELECT value FROM ratings WHERE image_id = ?", (image_id,)).fetchone()
    return rating[0] if rating else None


def _details(conn: sqlite3.Connection, source: Source, tags: list[query.EffectiveTag]) -> dict:
    """Всё о картинке. Времени выгрузки внутри нет: иначе файл менялся бы каждый раз."""
    image = _rows(
        conn, "SELECT sha256, width, height, format FROM images WHERE id = ?", source.image_id
    )[0]
    difficulty = _rows(conn, "SELECT * FROM difficulty WHERE image_id = ?", source.image_id)
    if difficulty:
        difficulty[0].pop("image_id")
        difficulty[0]["components"] = json.loads(difficulty[0]["components"])
    metrics = conn.execute(
        "SELECT name, value FROM metrics WHERE image_id = ? ORDER BY name", (source.image_id,)
    )
    rating = conn.execute(
        "SELECT value FROM ratings WHERE image_id = ?", (source.image_id,)
    ).fetchone()
    flags = _rows(
        conn,
        "SELECT favorite, hidden, drawn, note FROM image_flags WHERE image_id = ?",
        source.image_id,
    )
    collections = conn.execute(
        """SELECT c.name FROM collection_items i JOIN collections c ON c.id = i.collection_id
           WHERE i.image_id = ? ORDER BY c.name""",
        (source.image_id,),
    )
    return {
        "root": source.root,
        "path": source.rel_path,
        **image,
        "tags": [
            {"name": t.name, "category": t.category, "score": t.score, "source": t.source}
            for t in tags
        ],
        "difficulty": difficulty[0] if difficulty else None,
        "metrics": {row["name"]: row["value"] for row in metrics},
        "rating": rating[0] if rating else None,
        "flags": flags[0] if flags else None,
        "collections": [row[0] for row in collections],
    }


def _rows(conn: sqlite3.Connection, sql: str, image_id: int) -> list[dict]:
    return [dict(row) for row in conn.execute(sql, (image_id,))]


def render_json(details: dict) -> bytes:
    return json.dumps(details, ensure_ascii=False, indent=2).encode("utf-8")
