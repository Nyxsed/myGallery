"""Полная карточка картинки для веб-интерфейса."""

import json
import os
import sqlite3

from gallery import query, stages, userdata
from gallery.catalog import Flags, Item, load_flags
from gallery.config import AXES, Config
from gallery.difficulty import reason_text

TOP_REASONS = 8


def build_card(conn: sqlite3.Connection, config: Config, item: Item) -> dict:
    paths = [p for p in stages.live_paths(conn, item.id) if os.path.isfile(p)]
    image = conn.execute(
        "SELECT format, is_animated FROM images WHERE id = ?", (item.id,)
    ).fetchone()
    return {
        "id": item.id,
        "sha256": item.sha256,
        "width": item.width,
        "height": item.height,
        "format": image["format"],
        "animated": bool(image["is_animated"]),
        "size": item.size,
        "mtime": item.mtime_ns / 1e9,
        "added": item.added,
        "paths": paths,
        "missing": not paths,  # файлы пропали после последнего scan
        "tags": _tags(conn, config, item.id),
        "blocked": userdata.blocked_tags(conn, item.id),
        "metrics": dict(
            conn.execute(
                "SELECT name, value FROM metrics WHERE image_id = ? ORDER BY name", (item.id,)
            ).fetchall()
        ),
        "difficulty": _difficulty(conn, item.id),
        "collections": userdata.collections_of(conn, item.id),
        "flags": flags_dict(load_flags(conn).get(item.id, Flags())),
        "rating": _rating(conn, item.id),
    }


def flags_dict(flags: Flags) -> dict:
    return {
        "favorite": flags.favorite,
        "hidden": flags.hidden,
        "drawn": flags.drawn,
        "note": flags.note,
    }


def _tags(conn: sqlite3.Connection, config: Config, image_id: int) -> list[dict]:
    return [
        {
            "name": tag.name,
            "display": query.display_name(tag.name),
            "category": tag.category,
            "score": tag.score,
            "source": tag.source,
        }
        for tag in query.effective_tags(conn, config.tagger, image_id)
    ]


def _difficulty(conn: sqlite3.Connection, image_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM difficulty WHERE image_id = ?", (image_id,)).fetchone()
    if row is None:
        return None
    flat = [
        (axis, name, value)
        for axis, parts in json.loads(row["components"]).items()
        for name, value in parts.items()
    ]
    flat.sort(key=lambda part: (-abs(part[2]), part[1]))
    return {
        "score": row["score"],
        "level": row["level"],
        **{axis: row[axis] for axis in AXES},
        "kind": row["kind"],
        "version": row["version"],
        "reasons": [
            {"axis": axis, "text": reason_text(name, value), "effect": value}
            for axis, name, value in flat[:TOP_REASONS]
        ],
    }


def _rating(conn: sqlite3.Connection, image_id: int) -> int | None:
    row = conn.execute("SELECT value FROM ratings WHERE image_id = ?", (image_id,)).fetchone()
    return row[0] if row else None
