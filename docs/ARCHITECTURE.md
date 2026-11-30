# Архитектура anime-gallery

Что строим и как устроено. Правила работы агента — в `CLAUDE.md` в корне проекта. Если решение меняет что-то описанное здесь (схема, структура, конфиг, логика обновления), обнови этот файл и `docs/DECISIONS.md`.

## Цель

Приложение для сортировки, тегирования и просмотра картинок из локального хранилища. Коллекция (~20 000) собирается как референсы для личного использования: в основном аниме-арт, но есть и фото, манга, прочие картинки, в том числе 18+. Все они видны в галерее, кроме одного исключения: откровенные картинки с признаками юных персонажей не попадают в поиск, просмотр, статистику и экспорт (правило в `gallery/query.py`, не настраивается; сервер и экспорт обязаны его использовать). Все картинки лежат в одной папке, добавляются и удаляются, но не редактируются.

Распознавание и теги — только локальными автотеггерами и нейросетями: картинки не отправляются во внешние сервисы.

Нужен локальный каталог с возможностью:
- просматривать их, группировать в коллекции, ставить теги (автоматически и вручную);
- искать по тегам, папкам, характеристикам, а позже и по смыслу;
- **сортировать по сложности для рисования** (монохром, мало линий, плоская заливка, простой фон = легко). Владелец учится рисовать в стиле аниме/чиби с плоской заливкой, так что это ключевая функция;
- работать **инкрементально**: картинки добавляются, удаляются, переименовываются и переносятся, а повторный запуск обрабатывает только изменения.


## Расположение

- Проект: `E:\projects\Python\anime_gallery`.
- Картинки: `F:\img` (корень коллекции, задаётся в конфиге; корней может быть несколько).
- Данные: `E:\projects\Python\anime_gallery\data` (`data_dir` из конфига, не в git).
- Модели: `D:\AI\anime-gallery-models` (`models_dir` из конфига).

## Архитектура

```
E:\projects\Python\anime_gallery\
  pyproject.toml
  config.example.toml        # в git
  config.toml                # локальный, не в git
  gallery\                   # python-пакет
    cli.py                   # точка входа: `gallery <команда>`
    config.py  db.py  walk.py  scan.py  images.py  thumbs.py
    phash.py  dupes.py  purge.py
    metrics.py               # чистые функции метрик
    metrics_stage.py         # этап metrics: расчёт, запись, --describe
    pool.py                  # пул процессов для CPU-этапов
    stages.py                # реестр этапов и их версий
    tagger.py                # модели WD Tagger: реестр, скачивание, предобработка, ONNX
    tag_stage.py             # этап tag: конвейер, запись, удаление тегов модели
    query.py                 # эффективные теги и поиск (CLI, сервер, экспорт)
    difficulty.py            # формула сложности: чистые функции
    difficulty_stage.py      # признаки из базы, пересчёт, выборки, ручные оценки
    calibrate.py             # ридж-регрессия по оценкам, подбор картинок для оценки
    # следующие этапы: embeddings.py  export.py  server.py
  tools\metric_extremes.py   # HTML для проверки метрик глазами
  tools\difficulty_ladder.py # HTML с примерами каждого уровня сложности
  web\                       # фронтенд (vanilla JS + CSS, без сборщиков)
  tests\
  docs\ARCHITECTURE.md  docs\DECISIONS.md  docs\USAGE.md
  prompts\                   # задачи этапов 01–07
  data\                      # data_dir, не в git
```

Каталог данных (`data_dir` из конфига, по умолчанию `E:\projects\Python\anime_gallery\data`):
```
gallery.sqlite
thumbs\ab\abcdef....webp     # превью по хешу содержимого, 2 уровня
logs\
reports\                     # отчёты, например metric_extremes.html
backups\                     # копии БД (этап 07)
difficulty_weights.json      # действующие веса после калибровки
difficulty_weights_<дата>.json  # копии всех сохранённых калибровок
```

Каталог моделей (`models_dir` из конфига, по умолчанию `D:\AI\anime-gallery-models`): по папке на модель с `model.onnx` и `selected_tags.csv`.

## Конфиг (`config.toml`)

```toml
data_dir = "E:/projects/Python/anime_gallery/data"
models_dir = "D:/AI/anime-gallery-models"
roots = ["F:/img"]
extensions = [".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif"]
exclude_globs = ["**/.thumbnails/**", "**/@eaDir/**"]
workers = 8                    # процессы для CPU-этапов

[thumbs]
size = 320
quality = 80

[tagger]
model = "wd-eva02-large-v3"    # альтернатива: "wd-swinv2-v3" (быстрее)
store_min_score = 0.05         # в БД пишем всё, что выше этого
default_threshold = 0.35       # порог показа общих тегов
character_threshold = 0.85
providers = ["CUDAExecutionProvider", "DmlExecutionProvider", "CPUExecutionProvider"]
batch_size = 8

[difficulty]                   # веса и пороги, см. config.example.toml
min_ratings = 60

[server]
host = "127.0.0.1"
port = 8765
```

## Модель данных (SQLite, WAL)

Идентичность картинки — **хеш содержимого**, а не путь. Это позволяет пережить переименование и перенос.

- `images` — одна строка на уникальное содержимое: `id`, `sha256` (unique), `width`, `height`, `format`, `phash` (64-бит, для дублей), `is_animated`, `first_seen`, `orphaned_since` (с каких пор нет ни одного пути), `status` (`ok` | `error`), `error`.
- `files` — пути: `id`, `image_id`, `root`, `rel_path` (unique по root+rel_path), `path_key` (полный путь в нижнем регистре, unique), `size`, `mtime_ns`, `last_seen_scan`, `missing_since` (NULL, если файл на месте). Одно содержимое может лежать по нескольким путям (точные дубли).
- `scans` — журнал прогонов: время, счётчики.
- `stage_runs` — состояние обработки: `(image_id, stage, version)`, `done_at`, `error`. **Этап обрабатывает картинку, если у неё нет записи с текущей версией этапа.** Подняли версию этапа (новая модель, новый алгоритм) — всё пересчитается.
- `tags` — словарь: `id`, `name`, `category` (`general` | `character` | `rating` | `manual` | …).
- `auto_tags` — `(image_id, tag_id, model, score)`: всё со score ≥ `store_min_score`; пороги показа применяются при запросе. Версия этапа `tag` — `<алгоритм>:<модель>`.
- `manual_tags` — `(image_id, tag_id, added_at)`, плюс `manual_tag_blocks` для автотегов, которые пользователь явно удалил (чтобы они не возвращались).
- `metrics` — `(image_id, name, value)` или широкая таблица; сырые пиксельные метрики.
- `difficulty` — `image_id`, `score` (0–100), `level` (1–5), `version`, `components` (JSON с вкладом каждой метрики). Миграция v2 добавила отдельные оценки `lines`, `tone`, `subject` (0–100), по которым можно сортировать и фильтровать, и метку `kind` (`drawing` | `photo` | `pixel_art`). Таблица пересчитывается целиком (`gallery difficulty`) без `stage_runs`; в `version` — версия формулы и дата калибровки. Картинки, исключённые из выдачи, не оцениваются.
- `ratings` — ручные оценки сложности для калибровки: `image_id`, `value` (1 = легко, 2 = средне, 3 = сложно), `rated_at`.
- `collections`, `collection_items` — пользовательские группы.
- `image_flags` — `favorite`, `hidden`, `drawn` (уже нарисовал), заметка.
- `embeddings` — `image_id`, `model`, `vector` (BLOB float16) — этап 06.

Все пользовательские данные привязаны к `image_id` (содержимому), поэтому сохраняются при переносе файла.

## Логика инкрементального обновления

`gallery scan`:
1. Обходит корни (os.scandir, рекурсивно) с учётом extensions и exclude.
2. Если файл с тем же `root+rel_path`, `size` и `mtime_ns` уже есть в БД, он не изменился: хеш не считаем, только обновляем `last_seen_scan`.
3. Если файл новый или изменённый, считаем sha256 (потоково), затем:
   - такой хеш уже есть в `images` → это перенос, переименование или копия: создаём или обновляем запись в `files`, данные картинки сохраняются;
   - хеша нет → новая строка `images`.
4. Файлы, которых не видели в этом прогоне → `missing_since = now` (мягкое удаление). Если файл вернулся, флаг снимается.
5. `images`, у которых все `files` пропали, скрываются в UI. Окончательно удаляет их только `gallery purge --older-than 30d`: чистит строки и превью, но не трогает ручные данные без флага `--include-manual`.

`gallery update` = scan → thumbs → metrics → tag → difficulty (→ embed, если включено). Каждый этап берёт только картинки без актуальной `stage_runs`.

## Соглашения по реализации

- Чтение картинок: Pillow (+ pillow-avif-plugin при необходимости). Для метрик — OpenCV (`opencv-contrib-python-headless`, из contrib нужен `ximgproc.thinning`) и numpy.
- GIF и анимированный WebP: берётся первый кадр, ставится `images.is_animated`.
- Тяжёлые CPU-этапы — `ProcessPoolExecutor` с `workers` из конфига.
- Логи пишутся в `data_dir/logs`, в консоль выводится кратко.
- Прогресс (tqdm/rich). В конце прогона — сводка: новые / изменённые / удалённые / ошибки / время.
- Тестовые фикстуры в `tests/fixtures` генерируются кодом: монохромный скетч, плоская заливка, шумная детальная картинка, прозрачный PNG, файл с кириллицей в имени, битый файл.
