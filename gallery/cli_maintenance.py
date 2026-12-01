"""Команды этапа 07: update, экспорт и импорт тегов, бэкап и обслуживание базы."""

import argparse
import sqlite3
import time
from pathlib import Path

from gallery import sidecar_import
from gallery.backup import backup_database
from gallery.config import Config
from gallery.doctor import Report, apply_fix, diagnose, vacuum
from gallery.export import FORMATS, ExportOptions, output_dir, run_export
from gallery.lockfile import locked
from gallery.update import STEPS, StepResult, lock_path, plan_update, run_update, select_steps

SHOWN = 20  # строк в списках ошибок и примеров


def register(commands: argparse._SubParsersAction, positive) -> None:
    _register_update(commands, positive)
    _register_sidecars(commands, positive)
    command = commands.add_parser("backup", help="копия базы в data_dir/backups")
    command.set_defaults(handler=cmd_backup)
    command = commands.add_parser("doctor", help="проверить базу и превью")
    command.add_argument("--fix", action="store_true", help="исправить то, что безопасно")
    command.add_argument("--all", action="store_true", help="показать все ошибки файлов")
    command.set_defaults(handler=cmd_doctor)
    command = commands.add_parser("vacuum", help="сжать базу")
    command.set_defaults(handler=cmd_vacuum)


def _register_update(commands: argparse._SubParsersAction, positive) -> None:
    command = commands.add_parser("update", help="все этапы по порядку для новых картинок")
    command.add_argument("--only", action="append", choices=STEPS, default=[], help="только этап")
    command.add_argument("--skip", action="append", choices=STEPS, default=[], help="без этапа")
    command.add_argument("--limit", type=positive, help="не больше N картинок на этап")
    command.add_argument("--dry-run", action="store_true", help="только показать объём работы")
    command.set_defaults(handler=cmd_update)


def _register_sidecars(commands: argparse._SubParsersAction, positive) -> None:
    command = commands.add_parser("export-sidecars", help="выгрузить теги в sidecar-файлы")
    command.add_argument("--format", required=True, choices=FORMATS)
    command.add_argument("--out", type=Path, help="папка-зеркало (по умолчанию data_dir/export)")
    command.add_argument("--next-to-originals", action="store_true", help="рядом с картинками")
    command.add_argument("--threshold", type=float, help="порог общих тегов, 0–1")
    command.add_argument("--only-changed", action="store_true", help="только изменившееся")
    command.add_argument("--overwrite", action="store_true", help="заменять чужие файлы")
    command.add_argument("--limit", type=positive, help="не больше N картинок")
    command.add_argument("--dry-run", action="store_true", help="ничего не записывать")
    command.set_defaults(handler=cmd_export)

    command = commands.add_parser("import-sidecars", help="добавить теги из sidecar-файлов")
    command.add_argument("--format", required=True, choices=sidecar_import.FORMATS)
    command.add_argument(
        "--from", dest="folder", type=Path, help="папка-зеркало; без неё — рядом с картинками"
    )
    command.add_argument("--yes", action="store_true", help="записать (иначе только план)")
    command.set_defaults(handler=cmd_import)


def cmd_update(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> int:
    steps = select_steps(args.only, args.skip)
    if not steps:
        print("Не выбрано ни одного этапа.")
        return 2
    started = time.perf_counter()
    if args.dry_run:
        plan = plan_update(conn, config, steps, args.limit, progress=True)
        print("DRY-RUN: ничего не изменено.")
        if plan.scan is not None:
            print(f"  scan: {_counters(plan.scan)}")
        for stage, count in plan.waiting.items():
            print(f"  {stage}: будет обработано {count}")
        if "difficulty" in steps:
            print("  difficulty: оценки пересчитываются целиком")
        print(f"Время: {time.perf_counter() - started:.1f} с")
        return 0
    results = run_update(conn, config, steps, args.limit, progress=True, announce=_announce)
    print("\nИтог update:")
    for result in results:
        print(f"  {_step_line(result)}")
    for name in steps[len(results) :]:
        print(f"  {name}: не запускался")
    print(f"Общее время: {time.perf_counter() - started:.1f} с")
    return 1 if any(r.error for r in results) else 0


def _announce(result: StepResult) -> None:
    print(_step_line(result), flush=True)


def _step_line(result: StepResult) -> str:
    text = f"ОШИБКА ЭТАПА: {result.error}" if result.error else _counters(result.counters)
    return f"{result.name}: {text}; {result.seconds:.1f} с"


def _counters(counters: dict) -> str:
    return ", ".join(f"{key}: {value}" for key, value in counters.items())


def cmd_export(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> None:
    options = ExportOptions(
        format=args.format,
        out=args.out,
        next_to_originals=args.next_to_originals,
        threshold=args.threshold,
        only_changed=args.only_changed,
        overwrite=args.overwrite,
        dry_run=args.dry_run,
        limit=args.limit,
    )
    out = output_dir(config, options)
    print(f"Куда: {out.as_posix() if out else 'рядом с оригиналами'}", flush=True)
    started = time.perf_counter()
    summary = run_export(conn, config, options, progress=True)
    if args.dry_run:
        print("DRY-RUN: файлы не записаны.")
    print(f"export: {_counters(vars(summary))}; время: {time.perf_counter() - started:.1f} с")
    if summary.foreign:
        print("Чужие и изменённые файлы не тронуты. Заменить их: --overwrite (список в логе).")


def cmd_import(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> None:
    plan = sidecar_import.plan_import(conn, config, args.format, args.folder)
    print(
        f"Прочитано файлов: {plan.files}; новых тегов: {plan.total} у {len(plan.tags)} картинок; "
        f"неоднозначных: {plan.ambiguous}; недопустимых имён: {plan.invalid}; "
        f"ошибок: {plan.errors}"
    )
    for name, count in sidecar_import.tag_frequency(plan, SHOWN):
        print(f"{count:>7}  {name}")
    for image_id in list(plan.tags)[:SHOWN]:
        print(f"  {plan.paths[image_id]}: {', '.join(plan.tags[image_id])}")
    if not args.yes:
        print("Это только план. Чтобы добавить теги как ручные, добавь --yes.")
        return
    if plan.tags:
        print(f"Копия базы: {backup_database(config).path.as_posix()}")
        sidecar_import.apply_import(conn, plan)
    print(f"Добавлено ручных тегов: {plan.total}")


def cmd_backup(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> None:
    result = backup_database(config)
    print(f"Копия: {result.path.as_posix()} ({_megabytes(result.size)})")
    if result.removed:
        print(f"Удалены старые копии: {', '.join(result.removed)}")


def cmd_doctor(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> int:
    started = time.perf_counter()
    if not args.fix:
        report = diagnose(conn, config)
        _print_report(report, args.all)
    else:
        with locked(lock_path(config)):
            report = diagnose(conn, config)
            _print_report(report, args.all)
            if report.integrity:
                print("База повреждена: ничего не исправляю. Восстанови копию из backups.")
                return 1
            fixed = apply_fix(conn, report)
        print(
            f"Исправлено: в очередь thumbs {fixed.queued_thumbs}, удалено файлов "
            f"{fixed.removed_files}, строк {fixed.removed_rows}"
        )
        if fixed.queued_thumbs:
            print("Создать превью: gallery thumbs")
    print(f"Время: {time.perf_counter() - started:.1f} с")
    return 1 if report.integrity else 0


def _print_report(report: Report, show_all: bool) -> None:
    print(f"integrity_check: {'; '.join(report.integrity) or 'ok'}")
    orphans = ", ".join(f"{t}: {n}" for t, n in report.orphan_rows.items()) or "нет"
    print(f"Строки без родителя: {orphans}")
    print(f"Картинки без единого пути: {report.without_paths} (убирает purge)")
    print(f"Картинки без превью: {len(report.missing_thumbs)}")
    print(f"Превью без картинки: {len(report.orphan_thumbs)}")
    print(f"Брошенные временные файлы: {len(report.temporary)}")
    _print_list("Битые файлы", [f"{p}: {e}" for p, e in report.broken], show_all)
    lines = [f"[{s}] {p}: {e}" for s, p, e in report.stage_errors]
    _print_list("Ошибки этапов", lines, show_all)
    print(
        f"База: {_megabytes(report.database_bytes)}; превью: {report.thumbs_count} шт., "
        f"{_megabytes(report.thumbs_bytes)}; копии базы: {_megabytes(report.backups_bytes)}"
    )


def _print_list(title: str, lines: list[str], show_all: bool) -> None:
    print(f"{title}: {len(lines)}")
    shown = lines if show_all else lines[:SHOWN]
    for line in shown:
        print(f"  {line}")
    if len(lines) > len(shown):
        print(f"  … ещё {len(lines) - len(shown)}; все — с --all")


def cmd_vacuum(conn: sqlite3.Connection, config: Config, args: argparse.Namespace) -> None:
    started = time.perf_counter()
    with locked(lock_path(config)):
        before, after = vacuum(conn, config)
    print(
        f"База: {_megabytes(before)} → {_megabytes(after)}; "
        f"время: {time.perf_counter() - started:.1f} с"
    )


def _megabytes(size: int) -> str:
    return f"{size / 1_000_000:.1f} МБ"
