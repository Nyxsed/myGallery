# 01 — Каркас проекта, БД, инкрементальное сканирование, превью, дубли

Прочитай `docs/ARCHITECTURE.md`. Выполни только этот этап.

## Задача

1. **Каркас**: `pyproject.toml` (пакет `gallery`, entry point `gallery = gallery.cli:main`, CLI на `typer` или `argparse`), `config.example.toml`, `.gitignore` (config.toml, data, .venv), `docs/USAGE.md`, `docs/DECISIONS.md`. Настрой uv так, чтобы кэш лежал не на C: (подскажи переменные окружения в USAGE.md).

2. **config.py**: загрузка TOML, валидация (корни существуют, data_dir и models_dir создаются), понятные ошибки.

3. **db.py**: создание схемы из docs/ARCHITECTURE.md (сразу все таблицы, даже те, что понадобятся позже). Миграции через `PRAGMA user_version` и список функций миграции. WAL, foreign keys, индексы на `files(root, rel_path)`, `files(image_id)`, `images(sha256)`, `stage_runs(stage, version)`, `auto_tags(tag_id)`.

4. **stages.py**: реестр этапов `{name: version}` и хелперы:
   - `pending(stage) -> iterator[image_id]` — картинки со статусом ok, у которых есть хотя бы один не-missing файл и нет `stage_runs` с текущей версией;
   - `mark_done(image_id, stage)` / `mark_error(image_id, stage, msg)`;
   - `gallery status` — таблица: этап, версия, готово / ожидает / ошибки.

5. **scan.py** (`gallery scan [--root PATH] [--limit N] [--dry-run]`) — строго по алгоритму «Логика инкрементального обновления» из docs/ARCHITECTURE.md. Требования:
   - не пересчитывать хеш файлов, у которых не изменились size+mtime;
   - корректно обрабатывать: новый файл, изменённое содержимое по тому же пути, переименование или перенос, копию (два пути на один хеш), удаление, возврат удалённого файла;
   - при `--root`/`--limit` не помечать как missing файлы вне просканированной области;
   - заодно читать размеры и формат (Pillow, без полного декодирования там, где возможно); битые файлы → `images.status = error`;
   - итоговая сводка: new / moved / modified / unchanged / missing / restored / errors.

6. **thumbs.py** (этап `thumbs`, `gallery thumbs`): WebP `size×size` по длинной стороне, путь `thumbs/<sha[:2]>/<sha>.webp`, EXIF-ориентация, прозрачность на белом, первый кадр анимации. Пул процессов. Если превью уже есть на диске — не перегенерировать.

7. **Дубли**: в этапе `thumbs` (картинка уже декодирована) считать `phash` (imagehash или своя реализация DCT-хеша на numpy). Команда `gallery dupes [--distance 6]` выводит группы похожих (точные дубли по sha + почти дубли по phash). Для 20k сравнение «каждый с каждым» по 64-битным хешам на numpy через XOR+popcount блоками допустимо. BK-tree — если окажется медленно.

8. **purge** (`gallery purge --older-than 30d [--include-manual] [--yes]`): окончательно удаляет давно пропавшие картинки и их превью. Без `--yes` только показывает, что удалит.

9. **Тесты**: генерация фикстур, сценарий «скан → переименовать файл → скан → данные на месте», «удалить → скан → missing → вернуть → restored», «изменить содержимое → новый image», идемпотентность повторного скана (ноль изменений).

## Проверка (выполни и покажи вывод)

- `pytest` зелёный.
- `gallery scan --limit 200` на реальной папке, затем повторный `gallery scan --limit 200` → 0 new/modified.
- `gallery thumbs`, `gallery status`, `gallery dupes`.
- Замерь время полного скана, но запускай его только после моего подтверждения.

Обнови USAGE.md и DECISIONS.md, остановись и жди подтверждения.
