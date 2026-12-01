"""Точка входа: `gallery <команда>`."""

import argparse
import logging
import sqlite3
import sys
import threading
import time
import webbrowser
from dataclasses import asdict
from pathlib import Path

from gallery import cli_maintenance, query, stages, tagger
from gallery.backup import backup_database
from gallery.calibrate import CalibrationResult, calibrate, suggest
from gallery.config import Config, ConfigError, load_config
from gallery.db import connect
from gallery.difficulty import reason_text, top_reasons
from gallery.difficulty_stage import Row, easiest, rate, ratings, run_difficulty
from gallery.dupes import find_dupes
from gallery.lockfile import Busy
from gallery.metrics_stage import Distribution, describe, run_metrics
from gallery.purge import Candidate, apply_purge, parse_age, plan_purge
from gallery.scan import scan
from gallery.tag_stage import drop_model, plan_drop_model, run_tag
from gallery.thumbs import run_thumbs


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    args = build_parser().parse_args(_protect_query(sys.argv[1:] if argv is None else argv))
    try:
        config = load_config(Path(args.config))
        _setup_logging(config)
        conn = connect(config.db_path)
        try:
            code = args.handler(conn, config, args)
        finally:
            conn.close()
    except ConfigError as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 2
    except Busy as error:
        print(f"Не запущено: {error}. Дождись окончания.", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        print("Прервано. Уже обработанное сохранено.", file=sys.stderr)
        return 130
    return code or 0


def _protect_query(argv: list[str]) -> list[str]:
    """Запрос вида «-comic» argparse принял бы за опцию: добавляем пробел впереди."""
    if "--tags" in argv[:-1]:
        at = argv.index("--tags") + 1
        argv = argv[:at] + [" " + argv[at]] + argv[at + 1 :]
    if "find" not in argv:
        return argv
    start = argv.index("find") + 1
    options = ("-h", "--help", "--limit")
    return argv[:start] + [
        " " + a if a.startswith("-") and a.split("=")[0] not in options else a for a in argv[start:]
    ]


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

    command = commands.add_parser("tag", help="проставить теги локальной моделью")
    command.add_argument("--limit", type=_positive, help="не больше N картинок")
    command.add_argument("--model", help="модель вместо указанной в конфиге")
    mode = command.add_mutually_exclusive_group()
    mode.add_argument("--force", action="store_true", help="переразметить и уже готовые")
    mode.add_argument("--retry-errors", action="store_true", help="повторить с ошибками")
    mode.add_argument("--drop-model", metavar="NAME", help="удалить автотеги модели")
    command.add_argument("--yes", action="store_true", help="выполнить --drop-model")
    command.set_defaults(handler=cmd_tag)

    command = commands.add_parser("models", help="модели тегирования")
    actions = command.add_subparsers(dest="action", required=True)
    action = actions.add_parser("download", help="скачать модель в models_dir")
    action.add_argument("--model", help="модель вместо указанной в конфиге")
    action.set_defaults(handler=cmd_models_download)
    action = actions.add_parser("list", help="известные модели")
    action.set_defaults(handler=cmd_models_list)

    command = commands.add_parser("tags", help="посмотреть теги")
    actions = command.add_subparsers(dest="action", required=True)
    action = actions.add_parser("top", help="самые частые теги")
    action.add_argument("--n", type=_positive, default=100, help="сколько тегов")
    action.set_defaults(handler=cmd_tags_top)
    action = actions.add_parser("show", help="теги одной картинки")
    action.add_argument("image", help="путь к файлу или начало sha256")
    action.add_argument("--all", action="store_true", help="и теги ниже порогов")
    action.set_defaults(handler=cmd_tags_show)

    command = commands.add_parser("find", help="поиск по тегам: «a b -c d|e»")
    command.add_argument("query", help="пробел — И, -тег — НЕ, a|b — ИЛИ")
    command.add_argument("--limit", type=_positive, help="показать не больше N путей")
    command.set_defaults(handler=cmd_find)

    command = commands.add_parser("difficulty", help="пересчитать оценки сложности")
    command.add_argument("--dry-run", action="store_true", help="посчитать, но не записывать")
    command.add_argument("--start-weights", action="store_true", help="без весов калибровки")
    command.set_defaults(handler=cmd_difficulty)

    command = commands.add_parser("easy", help="самые простые картинки")
    command.add_argument("--n", type=_positive, default=20, help="сколько картинок")
    command.add_argument("--tags", help='запрос по тегам, например "1girl -multiple_girls"')
    command.add_argument("--level", type=int, choices=range(1, 6), help="только этот уровень")
    command.set_defaults(handler=cmd_easy)

    command = commands.add_parser("rate", help="оценить сложность: 1 легко, 2 средне, 3 сложно")
    command.add_argument("image", help="путь к файлу или начало sha256")
    command.add_argument("value", type=int, choices=(1, 2, 3))
    command.set_defaults(handler=cmd_rate)

    command = commands.add_parser("rate-suggest", help="что оценить, чтобы помочь калибровке")
    command.add_argument("--n", type=_positive, default=30, help="сколько картинок")
    command.set_defaults(handler=cmd_rate_suggest)

    command = commands.add_parser("calibrate", help="подобрать веса по своим оценкам")
    command.add_argument("--dry-run", action="store_true", help="только показать результат")
    command.set_defaults(handler=cmd_calibrate)

    command = commands.add_parser("serve", help="веб-интерфейс на 127.0.0.1")
    command.add_argument("--port", type=_positive, help="порт вместо указанного в конфиге")
    command.add_argument("--open", action="store_true", help="открыть в браузере")
    command.set_defaults(handler=cmd_serve)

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
    cli_maintenance.register(commands, _positive)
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


def cmd_tag(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> None:
    if args.drop_model:
        _drop_model(conn, args.drop_model, args.yes)
        return
    started = time.perf_counter()
    summary = run_tag(
        conn, config, args.model, args.limit, args.force, args.retry_errors, progress=True
    )
    _print_summary("tag", asdict(summary), started)
    if summary.tagged and summary.seconds:
        speed = summary.tagged / summary.seconds
        left = len(list(stages.pending(conn, "tag", _tag_version(config, args.model))))
        print(f"Скорость: {speed:.1f} картинок/с (без загрузки модели)")
        print(f"Осталось: {left}, примерно {left / speed / 60:.0f} мин")
    if summary.provider == "CPUExecutionProvider":
        print("Внимание: работает только CPU. Проверь установку GPU-пакета (docs/USAGE.md).")


def _drop_model(conn: sqlite3.Connection, model: str, confirmed: bool) -> None:
    plan = plan_drop_model(conn, model)
    print(
        f"Модель {plan.model}: автотегов {plan.tags} у {plan.images} картинок, "
        f"отметок этапа {plan.runs}"
    )
    if not confirmed:
        print("Это только план. Чтобы удалить, добавь --yes. Ручные теги не затрагиваются.")
        return
    drop_model(conn, model)
    print("Удалено.")


def cmd_models_download(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> None:
    name = args.model or config.tagger.model
    print(f"Скачиваю {name} в {config.models_dir.as_posix()}")
    print(f"Готово: {tagger.download(config.models_dir, name).as_posix()}")


def cmd_models_list(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> None:
    for name, spec in tagger.MODELS.items():
        state = "скачана" if tagger.is_downloaded(config.models_dir, name) else "нет"
        mark = " (в конфиге)" if name == config.tagger.model else ""
        print(f"{name:<22}{state:<10}{spec.repo}{mark}")


def cmd_tags_top(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> None:
    rows = query.top_tags(conn, config.tagger, args.n)
    if not rows:
        print("Тегов пока нет: запусти gallery tag.")
    for name, category, count in rows:
        print(f"{count:>7}  {category:<10}{query.display_name(name)}")


def cmd_tags_show(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> None:
    ids = query.resolve_image(conn, args.image)
    if len(ids) != 1:
        print("Картинка не найдена." if not ids else "Под это начало sha256 подходят несколько.")
        return
    if ids[0] in query.restricted_ids(conn):
        print("Эта картинка исключена из выдачи (см. docs/USAGE.md).")
        return
    print(", ".join(stages.live_paths(conn, ids[0])) or "(файлов нет на месте)")
    tags = query.effective_tags(conn, config.tagger, ids[0])
    if not tags:
        print(f"Тегов выше порогов нет (модель {config.tagger.model}).")
    for tag in tags:
        score = "ручной" if tag.score is None else f"{tag.score:.2f}"
        print(f"{score:>7}  {tag.category:<10}{query.display_name(tag.name)}")
    if args.all:
        print("\nВсё, что записала модель:")
        for name, category, value in query.stored_tags(conn, config.tagger.model, ids[0]):
            print(f"{value:>7.2f}  {category:<10}{query.display_name(name)}")


def cmd_find(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> None:
    result = query.find(conn, config.tagger, args.query)
    if result.unknown:
        print(f"Нет таких тегов: {', '.join(result.unknown)}", file=sys.stderr)
    for path in result.paths[: args.limit]:
        print(path)
    print(f"Найдено: {len(result.paths)}", file=sys.stderr)


def cmd_difficulty(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> None:
    started = time.perf_counter()
    summary = run_difficulty(conn, config, args.dry_run, args.start_weights)
    if args.dry_run:
        print("DRY-RUN: оценки не записаны.")
    _print_summary("difficulty", asdict(summary), started)
    if summary.waiting:
        print("У части картинок нет метрик или тегов: запусти gallery metrics и gallery tag.")


def cmd_easy(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> None:
    rows = easiest(conn, config, args.n, args.tags, args.level)
    for row in rows:
        print(_difficulty_line(row))
    if not rows:
        print("Ничего не найдено (проверь, что запускался gallery difficulty).", file=sys.stderr)


def cmd_rate(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> None:
    ids = query.resolve_image(conn, args.image)
    if len(ids) != 1:
        print("Картинка не найдена." if not ids else "Под это начало sha256 подходят несколько.")
        return
    try:
        rate(conn, ids[0], args.value)
    except ValueError as error:
        print(f"Не сохранено: {error}.")
        return
    print(f"Сохранено. Всего оценок: {len(ratings(conn))}")


def cmd_rate_suggest(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> None:
    rows = suggest(conn, args.n)
    for row in rows:
        print(_difficulty_line(row))
    if not rows:
        print("Нечего предложить: запусти gallery difficulty.", file=sys.stderr)
        return
    print(f"Оценок сейчас: {len(ratings(conn))}. Оценить: gallery rate <путь> 1|2|3")


def cmd_calibrate(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> None:
    if not args.dry_run:
        print(f"Копия базы: {backup_database(config).path.as_posix()}")
    _print_calibration(calibrate(conn, config, args.dry_run), args.dry_run)


def cmd_serve(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> None:
    from gallery.server import serve  # FastAPI нужен только этой команде

    port = args.port or config.server.port
    address = f"http://{config.server.host}:{port}"
    print(f"Веб-интерфейс: {address}  (остановить: Ctrl+C)", flush=True)
    if args.open:
        # Браузер открывается с задержкой, когда сервер уже слушает порт.
        threading.Timer(1.5, webbrowser.open, [address]).start()
    serve(config, port)


def _print_calibration(result: CalibrationResult, dry_run: bool) -> None:
    if not result.enough:
        print(f"Мало оценок: {result.count}, нужно не меньше {result.required}.")
        return
    print(f"Оценок: {result.count}; alpha: {result.alpha}")
    print(f"Spearman стартовой формулы: {result.before:.3f}")
    print(f"Spearman после калибровки (на отложенных картинках): {result.after:.3f}")
    print("Самые весомые признаки:")
    ranked = sorted(result.weights.items(), key=lambda item: (-abs(item[1]), item[0]))
    for name, weight in ranked[:12]:
        print(f"  {weight:>+7.3f}  {name}")
    if not result.improved:
        print("Лучше не стало: веса не сохранены.")
    elif dry_run:
        print("DRY-RUN: стало лучше, но веса не сохранены.")
    else:
        print(f"Веса сохранены: {result.saved}. Теперь запусти gallery difficulty.")


def _difficulty_line(row: Row) -> str:
    reasons = "; ".join(reason_text(*item) for item in top_reasons(row.components, row.level))
    kind = "" if row.kind == "drawing" else f" [{row.kind}]"
    return (
        f"{row.score:>5.1f}  ур.{row.level}  Л{row.lines:>3.0f} Т{row.tone:>3.0f} "
        f"С{row.subject:>3.0f}{kind}  {row.path}\n         {reasons}"
    )


def _tag_version(config: Config, model: str | None = None) -> str:
    return stages.version_of("tag", model or config.tagger.model)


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
    print(f"{'этап':<12}{'версия':<22}{'готово':>8}{'ожидает':>9}{'ошибки':>8}")
    for s in stages.status(conn, {"tag": _tag_version(config)}):
        print(f"{s.name:<12}{s.version:<22}{s.done:>8}{s.pending:>9}{s.errors:>8}")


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
