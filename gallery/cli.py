"""Точка входа: `gallery <команда>`."""

import argparse
import logging
import sqlite3
import sys
import time
from dataclasses import asdict
from pathlib import Path

from gallery import stages
from gallery.config import Config, ConfigError, load_config
from gallery.db import connect
from gallery.dupes import find_dupes
from gallery.metrics_stage import Distribution, describe, run_metrics
from gallery.purge import Candidate, apply_purge, parse_age, plan_purge
from gallery.scan import scan
from gallery.thumbs import run_thumbs


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    args = build_parser().parse_args(argv)
    try:
        config = load_config(Path(args.config))
        _setup_logging(config)
        conn = connect(config.db_path)
        try:
            args.handler(conn, config, args)
        finally:
            conn.close()
    except ConfigError as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Прервано. Уже обработанное сохранено.", file=sys.stderr)
        return 130
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gallery", description="Локальный каталог картинок")
    parser.add_argument("--config", default="config.toml", help="путь к конфигу")
    commands = parser.add_subparsers(dest="command", required=True)

    command = commands.add_parser("scan", help="найти новые, перенесённые и пропавшие файлы")
    command.add_argument("--root", help="только эта папка внутри roots")
    command.add_argument("--limit", type=_positive, help="только первые N файлов")
    command.add_argument("--dry-run", action="store_true", help="ничего не записывать в базу")
    command.set_defaults(handler=cmd_scan)

    command = commands.add_parser("thumbs", help="сделать превью и pHash")
    command.add_argument("--limit", type=_positive, help="не больше N картинок")
    command.add_argument("--retry-errors", action="store_true", help="повторить с ошибками")
    command.set_defaults(handler=cmd_thumbs)

    command = commands.add_parser("metrics", help="посчитать пиксельные метрики")
    command.add_argument("--limit", type=_positive, help="не больше N картинок")
    mode = command.add_mutually_exclusive_group()
    mode.add_argument("--force", action="store_true", help="пересчитать и уже готовые")
    mode.add_argument("--retry-errors", action="store_true", help="повторить с ошибками")
    mode.add_argument("--describe", action="store_true", help="только распределения метрик")
    command.set_defaults(handler=cmd_metrics)

    command = commands.add_parser("status", help="состояние этапов")
    command.set_defaults(handler=cmd_status)

    command = commands.add_parser("dupes", help="группы дублей")
    command.add_argument("--distance", type=int, default=6, choices=range(65), metavar="0-64")
    command.set_defaults(handler=cmd_dupes)

    command = commands.add_parser("purge", help="удалить из базы давно пропавшие картинки")
    command.add_argument("--older-than", type=_age, required=True, help="например, 30d")
    command.add_argument("--include-manual", action="store_true", help="и ручные данные")
    command.add_argument("--yes", action="store_true", help="выполнить (иначе только показать)")
    command.set_defaults(handler=cmd_purge)
    return parser


def cmd_scan(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> None:
    started = time.perf_counter()
    summary = scan(conn, config, args.root, args.limit, args.dry_run, progress=True)
    if args.dry_run:
        print("DRY-RUN: база не изменена.")
    _print_summary("scan", asdict(summary), started)
    if args.limit:
        print("С --limit пропавшие файлы не помечаются.")


def cmd_thumbs(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> None:
    started = time.perf_counter()
    summary = run_thumbs(conn, config, args.limit, args.retry_errors, progress=True)
    _print_summary("thumbs", asdict(summary), started)


def cmd_metrics(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> None:
    if args.describe:
        _print_distributions(describe(conn))
        return
    started = time.perf_counter()
    summary = run_metrics(conn, config, args.limit, args.force, args.retry_errors, progress=True)
    _print_summary("metrics", asdict(summary), started)
    elapsed = time.perf_counter() - started
    if summary.computed:
        print(f"Скорость: {summary.computed / elapsed:.1f} картинок/с")


def _print_distributions(rows: list[Distribution]) -> None:
    if not rows:
        print("Метрик пока нет: запусти gallery metrics.")
        return
    columns = ("min", "p10", "median", "p90", "max", "mean")
    print(f"{'метрика':<22}{'кол-во':>8}" + "".join(f"{c:>11}" for c in columns))
    for row in rows:
        values = (row.minimum, row.p10, row.median, row.p90, row.maximum, row.mean)
        print(f"{row.name:<22}{row.count:>8}" + "".join(f"{v:>11.4g}" for v in values))


def cmd_status(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> None:
    images, broken = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(status = 'error'), 0) FROM images"
    ).fetchone()
    files, missing = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(missing_since IS NOT NULL), 0) FROM files"
    ).fetchone()
    print(f"Картинок: {images} (битых: {broken}); путей: {files} (пропавших: {missing})")
    print(f"{'этап':<12}{'версия':<10}{'готово':>8}{'ожидает':>9}{'ошибки':>8}")
    for s in stages.status(conn):
        print(f"{s.name:<12}{s.version:<10}{s.done:>8}{s.pending:>9}{s.errors:>8}")


def cmd_dupes(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> None:
    started = time.perf_counter()
    groups = find_dupes(conn, args.distance)
    for title, found in (("Точные дубли", groups.exact), ("Похожие", groups.similar)):
        print(f"\n{title}: групп {len(found)}")
        for number, group in enumerate(found, start=1):
            print(f"  [{number}]")
            for path in group:
                print(f"    {path}")
    print(f"\nВремя: {time.perf_counter() - started:.1f} с")


def cmd_purge(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> None:
    plan = plan_purge(conn, args.older_than, args.include_manual)
    _print_candidates("Будут удалены из базы вместе с превью", plan.delete)
    _print_candidates("Есть ручные данные: останутся, чистятся только превью и расчёты", plan.keep)
    print(f"Старых пропавших путей у существующих картинок: {len(plan.stale_paths)}")
    if not args.yes:
        print("Это только план. Чтобы выполнить, добавь --yes.")
        return
    apply_purge(conn, config, plan)
    print("Выполнено. Файлы в папках коллекции не изменялись.")


def _print_candidates(title: str, candidates: list[Candidate]) -> None:
    print(f"{title}: {len(candidates)}")
    for candidate in candidates:
        mark = " [ручные данные]" if candidate.has_manual else ""
        paths = ", ".join(candidate.paths) or "(путей нет)"
        print(f"  {candidate.sha256[:12]}{mark} {paths}")


def _print_summary(name: str, counters: dict[str, int], started: float) -> None:
    elapsed = time.perf_counter() - started
    text = ", ".join(f"{key}: {value}" for key, value in counters.items())
    print(f"{name}: {text}; время: {elapsed:.1f} с")
    logging.getLogger("gallery").info("%s: %s; %.1f с", name, text, elapsed)


def _positive(text: str) -> int:
    value = int(text)
    if value <= 0:
        raise argparse.ArgumentTypeError("нужно положительное число")
    return value


def _age(text: str):
    try:
        return parse_age(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def _utf8_output() -> None:
    """Кириллица и эмодзи в путях не должны ронять вывод в консоли Windows."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _setup_logging(config: Config) -> None:
    """Подробности — в файл; в консоль идут только сводки команд."""
    config.logs_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(config.logs_dir / "gallery.log", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logger = logging.getLogger("gallery")
    for old in list(logger.handlers):
        logger.removeHandler(old)
        old.close()
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


if __name__ == "__main__":
    sys.exit(main())
