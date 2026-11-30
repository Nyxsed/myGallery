"""HTML-страница с крайними значениями каждой метрики для проверки глазами.

Запуск: uv run python tools/metric_extremes.py
Пишет только в data_dir; картинки коллекции не изменяются.
"""

import argparse
import html
import os
import sqlite3
import sys
from itertools import groupby
from pathlib import Path

from gallery import stages
from gallery.config import Config, ConfigError, load_config
from gallery.db import connect
from gallery.metrics_stage import current_metrics
from gallery.thumbs import thumb_path

COUNT = 10
FLAGS = {"is_grayscale", "likely_comic"}  # значения только 0 и 1

_PAGE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><title>Крайние значения метрик</title>
<style>
body {{ font: 14px sans-serif; margin: 16px; background: #1e1e1e; color: #ddd; }}
a {{ color: #8ab4f8; }}
.row {{ display: flex; flex-wrap: wrap; gap: 8px; }}
figure {{ margin: 0; width: 180px; }}
img {{ width: 180px; height: 180px; object-fit: contain; background: #333; }}
figcaption {{ overflow-wrap: anywhere; font-size: 12px; }}
</style></head><body>
<h1>Крайние значения метрик</h1>
<p>{nav}</p>
{sections}
</body></html>
"""


def build_page(
    conn: sqlite3.Connection, config: Config, output: Path, count: int = COUNT
) -> list[str]:
    """Пишет страницу и возвращает имена метрик, вошедших в неё."""
    names, sections = [], []
    # Строки отсортированы по (name, value).
    for name, group in groupby(current_metrics(conn).fetchall(), key=lambda row: row["name"]):
        rows = list(group)
        names.append(name)
        parts = [f'<h2 id="{name}">{name} <small>(картинок: {len(rows)})</small></h2>']
        for title, chosen in _selections(name, rows, count):
            cards = "".join(_card(conn, config, row, output.parent) for row in chosen)
            parts.append(f'<h3>{title}</h3><div class="row">{cards}</div>')
        sections.append("\n".join(parts))
    nav = " · ".join(f'<a href="#{name}">{name}</a>' for name in names)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(_PAGE.format(nav=nav, sections="\n".join(sections)), encoding="utf-8")
    return names


def _selections(name: str, rows: list, count: int) -> list[tuple[str, list]]:
    """У флага «крайние» — это две группы: иначе нехватку единиц заполнили бы нули."""
    if name not in FLAGS:
        return [("Минимум", rows[:count]), ("Максимум", rows[::-1][:count])]
    result = []
    for value in (0, 1):
        matched = [row for row in rows if row["value"] == value]
        result.append((f"Значение {value} (всего: {len(matched)})", matched[:count]))
    return result


def _card(conn: sqlite3.Connection, config: Config, row: sqlite3.Row, base: Path) -> str:
    """Превью со ссылкой на оригинал, значение и имя файла."""
    thumb = thumb_path(config.thumbs_dir, row["sha256"])
    source = Path(os.path.relpath(thumb, base)).as_posix()
    original = stages.live_paths(conn, row["image_id"])[0]
    name = html.escape(Path(original).name)
    return (
        f'<figure><a href="{html.escape(Path(original).as_uri())}" target="_blank">'
        f'<img src="{html.escape(source)}" loading="lazy" alt="нет превью"></a>'
        f"<figcaption><b>{row['value']:.4g}</b><br>{name}</figcaption></figure>"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Крайние значения метрик")
    parser.add_argument("--config", default="config.toml", help="путь к конфигу")
    parser.add_argument("--output", help="куда записать HTML (по умолчанию в data_dir/reports)")
    args = parser.parse_args(argv)
    try:
        config = load_config(Path(args.config))
    except ConfigError as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 2
    output = Path(args.output or config.data_dir / "reports" / "metric_extremes.html").resolve()
    if any(output.as_posix().lower().startswith(r.lower().rstrip("/") + "/") for r in config.roots):
        print("Ошибка: нельзя писать в папки с картинками", file=sys.stderr)
        return 2
    conn = connect(config.db_path)
    try:
        names = build_page(conn, config, output)
    finally:
        conn.close()
    if not names:
        print("Метрик пока нет: запусти gallery metrics.")
    print(f"Метрик: {len(names)}. Страница: {output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
