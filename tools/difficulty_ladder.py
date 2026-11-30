"""HTML-«лестница»: случайные превью каждого уровня сложности для проверки глазами.

Запуск: uv run python tools/difficulty_ladder.py
Пишет только в data_dir; картинки коллекции не изменяются.
Исключённые из выдачи картинки на страницу не попадают.
"""

import argparse
import html
import os
import random
import sqlite3
import sys
from pathlib import Path

from gallery.config import Config, ConfigError, is_inside, load_config
from gallery.db import connect
from gallery.difficulty import reason_text, top_reasons
from gallery.difficulty_stage import Row, scored_rows
from gallery.thumbs import thumb_path

COUNT = 12

_PAGE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><title>Лестница сложности</title>
<style>
body {{ font: 14px sans-serif; margin: 16px; background: #1e1e1e; color: #ddd; }}
a {{ color: #8ab4f8; }}
.row {{ display: flex; flex-wrap: wrap; gap: 12px; }}
figure {{ margin: 0; width: 220px; }}
img {{ width: 220px; height: 220px; object-fit: contain; background: #333; }}
figcaption {{ overflow-wrap: anywhere; font-size: 12px; }}
ul {{ margin: 4px 0; padding-left: 16px; }}
</style></head><body>
<h1>Лестница сложности</h1>
<p>Уровень 1 — самые простые. {nav}</p>
{sections}
</body></html>
"""


def build_page(
    conn: sqlite3.Connection, config: Config, output: Path, count: int = COUNT, seed: int = 0
) -> int:
    """Пишет страницу и возвращает число картинок на ней."""
    rows = scored_rows(conn)
    rng = random.Random(seed)
    sections, total = [], 0
    for level in range(1, 6):
        found = [row for row in rows if row.level == level]
        chosen = sorted(rng.sample(found, min(count, len(found))), key=lambda r: r.score)
        total += len(chosen)
        cards = "".join(_card(config, row, output.parent) for row in chosen)
        sections.append(
            f'<h2 id="l{level}">Уровень {level} <small>(картинок: {len(found)})</small></h2>'
            f'<div class="row">{cards}</div>'
        )
    nav = " · ".join(f'<a href="#l{n}">уровень {n}</a>' for n in range(1, 6))
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(_PAGE.format(nav=nav, sections="\n".join(sections)), encoding="utf-8")
    return total


def _card(config: Config, row: Row, base: Path) -> str:
    thumb = thumb_path(config.thumbs_dir, row.sha256)
    source = Path(os.path.relpath(thumb, base)).as_posix()
    reasons = "".join(
        f"<li>{html.escape(reason_text(name, effect))}</li>"
        for name, effect in top_reasons(row.components, row.level)
    )
    kind = "" if row.kind == "drawing" else f" · <b>{row.kind}</b>"
    return (
        f'<figure><a href="{html.escape(Path(row.path).as_uri())}" target="_blank">'
        f'<img src="{html.escape(source)}" loading="lazy" alt="нет превью"></a>'
        f"<figcaption><b>{row.score:.0f}</b>{kind}<br>"
        f"линии {row.lines:.0f} · тон {row.tone:.0f} · сюжет {row.subject:.0f}"
        f"<ul>{reasons}</ul>{html.escape(Path(row.path).name)}</figcaption></figure>"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Лестница сложности")
    parser.add_argument("--config", default="config.toml", help="путь к конфигу")
    parser.add_argument("--output", help="куда записать HTML (по умолчанию в data_dir/reports)")
    parser.add_argument("--seed", type=int, default=0, help="другое число — другая выборка")
    args = parser.parse_args(argv)
    try:
        config = load_config(Path(args.config))
    except ConfigError as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 2
    output = Path(args.output or config.data_dir / "reports" / "difficulty_ladder.html").resolve()
    if any(is_inside(output.as_posix(), root) for root in config.roots):
        print("Ошибка: нельзя писать в папки с картинками", file=sys.stderr)
        return 2
    conn = connect(config.db_path)
    try:
        total = build_page(conn, config, output, seed=args.seed)
    finally:
        conn.close()
    if not total:
        print("Оценок пока нет: запусти gallery difficulty.")
    print(f"Картинок на странице: {total}. Страница: {output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
