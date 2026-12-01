"""Эффективные теги и поиск по ним. Этим модулем пользуются CLI, а позже сервер и экспорт.

Эффективные теги = автотеги модели выше порога своей категории + ручные − заблокированные.
Из оценок возраста (rating) берётся одна, с наибольшим score. Пороги применяются здесь,
а не при записи: их можно менять без перепрогона.

Откровенные картинки с признаками юных персонажей не попадают ни в какую выдачу.
Это правило не настраивается и не зависит от порогов, модели и ручных блокировок.
"""

import re
import sqlite3
from collections import Counter
from dataclasses import dataclass

from gallery import stages
from gallery.config import TaggerConfig, normalize_path

_CATEGORY_ORDER = {"rating": 0, "character": 1, "general": 2, "manual": 3}

# Признаки намеренно берутся с запасом: лучше скрыть лишнее.
_YOUTH_TAGS = (
    "loli",
    "shota",
    "child",
    "child_on_child",
    "baby",
    "aged_down",
    "oppai_loli",
    "onee-loli",
    "onee-shota",
    "onii-shota",
    "randoseru",
    "kindergarten_uniform",
    "tomoeda_elementary_school_uniform",
    "nanairogaoka_middle_school_uniform",
    "tokyo-3_middle_school_uniform",
)
_EXPLICIT_TAGS = (
    "nude",
    "completely_nude",
    "topless",
    "bottomless",
    "nipples",
    "areola_slip",
    "pubic_hair",
    "pussy",
    "penis",
    "testicles",
    "anus",
    "sex",
    "clothed_sex",
    "after_sex",
    "vaginal",
    "anal",
    "fellatio",
    "cunnilingus",
    "paizuri",
    "handjob",
    "fingering",
    "masturbation",
    "cum",
)
_EXPLICIT_RATINGS = ("questionable", "explicit")
_YOUTH_MIN_SCORE = 0.2
_EXPLICIT_MIN_SCORE = 0.35


@dataclass(frozen=True)
class EffectiveTag:
    name: str
    category: str
    score: float | None  # None у ручного тега
    source: str  # "auto" | "manual"


@dataclass(frozen=True)
class Term:
    names: tuple[str, ...]  # варианты через «|»
    negated: bool = False


@dataclass(frozen=True)
class SearchResult:
    paths: list[str]
    unknown: list[str]  # тегов из запроса нет в словаре


# Автотеги модели, прошедшие порог и не заблокированные пользователем.
_AUTO = """
    SELECT a.image_id, a.tag_id, t.name, t.category, a.score
    FROM auto_tags a JOIN tags t ON t.id = a.tag_id
    WHERE a.model = :model
      AND CASE t.category
            WHEN 'rating' THEN NOT EXISTS (
                SELECT 1 FROM auto_tags o JOIN tags u ON u.id = o.tag_id
                WHERE o.image_id = a.image_id AND o.model = a.model AND u.category = 'rating'
                  AND (o.score > a.score OR (o.score = a.score AND o.tag_id < a.tag_id)))
            WHEN 'character' THEN a.score >= :character
            ELSE a.score >= :general
          END
      AND NOT EXISTS (SELECT 1 FROM manual_tag_blocks b
                      WHERE b.image_id = a.image_id AND b.tag_id = a.tag_id)
"""

_MANUAL = """
    SELECT m.image_id, m.tag_id, t.name, t.category, NULL AS score
    FROM manual_tags m JOIN tags t ON t.id = m.tag_id
"""


def _params(tagger: TaggerConfig) -> dict[str, object]:
    return {
        "model": tagger.model,
        "general": tagger.default_threshold,
        "character": tagger.character_threshold,
    }


def effective_tags(
    conn: sqlite3.Connection, tagger: TaggerConfig, image_id: int
) -> list[EffectiveTag]:
    """Теги одной картинки; ручной тег заменяет одноимённый автоматический."""
    params = {**_params(tagger), "image": image_id}
    found: dict[str, EffectiveTag] = {}
    for sql, source in ((_AUTO, "auto"), (_MANUAL, "manual")):
        rows = conn.execute(f"SELECT * FROM ({sql}) WHERE image_id = :image", params)
        for row in rows:
            tag = EffectiveTag(row["name"], row["category"], row["score"], source)
            found[tag.name] = tag
    return sorted(
        found.values(),
        key=lambda t: (_CATEGORY_ORDER.get(t.category, 9), -(t.score or 1.0), t.name),
    )


def tag_scores(
    conn: sqlite3.Connection, tagger: TaggerConfig, names: set[str]
) -> dict[str, dict[int, float]]:
    """Вероятности тегов как непрерывные значения: имя → {image_id: 0..1}.

    Берётся всё записанное моделью, без порогов показа; ручной тег — 1,
    заблокированный пользователем не учитывается.
    """
    result: dict[str, dict[int, float]] = {name: {} for name in names}
    if not names:
        return result
    marks = ",".join(f":name{i}" for i in range(len(names)))
    params = {"model": tagger.model, **{f"name{i}": n for i, n in enumerate(sorted(names))}}
    auto = f"""SELECT a.image_id, t.name, a.score FROM auto_tags a JOIN tags t ON t.id = a.tag_id
        WHERE a.model = :model AND t.name IN ({marks})
          AND NOT EXISTS (SELECT 1 FROM manual_tag_blocks b
                          WHERE b.image_id = a.image_id AND b.tag_id = a.tag_id)"""
    manual = f"""SELECT m.image_id, t.name, 1.0 AS score
        FROM manual_tags m JOIN tags t ON t.id = m.tag_id WHERE t.name IN ({marks})"""
    for image_id, name, score in conn.execute(f"{auto} UNION ALL {manual}", params):
        result[name][image_id] = max(score, result[name].get(image_id, 0.0))
    return result


def restricted_ids(conn: sqlite3.Connection) -> set[int]:
    """Картинки, исключённые из любой выдачи (см. описание модуля)."""
    youth = _ids_with_tags(conn, _YOUTH_TAGS, _YOUTH_MIN_SCORE)
    if not youth:
        return set()
    explicit = _ids_with_tags(conn, _EXPLICIT_TAGS, _EXPLICIT_MIN_SCORE)
    return youth & (explicit | _explicitly_rated(conn))


def _ids_with_tags(conn: sqlite3.Connection, names: tuple[str, ...], minimum: float) -> set[int]:
    marks = ",".join("?" * len(names))
    rows = conn.execute(
        f"""SELECT a.image_id FROM auto_tags a JOIN tags t ON t.id = a.tag_id
            WHERE t.name IN ({marks}) AND a.score >= ?
            UNION
            SELECT m.image_id FROM manual_tags m JOIN tags t ON t.id = m.tag_id
            WHERE t.name IN ({marks})""",
        (*names, minimum, *names),
    )
    return {row[0] for row in rows}


def _explicitly_rated(conn: sqlite3.Connection) -> set[int]:
    """Картинки, у которых по любой из моделей главный рейтинг — откровенный."""
    rows = conn.execute(
        """SELECT image_id, name, MAX(score) FROM (
               SELECT a.image_id, a.model, t.name, a.score
               FROM auto_tags a JOIN tags t ON t.id = a.tag_id WHERE t.category = 'rating'
           ) GROUP BY image_id, model"""
    )
    return {row["image_id"] for row in rows if row["name"] in _EXPLICIT_RATINGS}


def unlabeled_ids(conn: sqlite3.Connection) -> set[int]:
    """Картинки, которых не видела ни одна модель: проверить исключение из выдачи нечем.

    Они не участвуют в поиске и статистике; веб-интерфейс показывает их отдельной категорией.
    Оставшиеся автотеги считаются разметкой: иначе tag --force прятал бы всю галерею.
    """
    # Большая таблица auto_tags читается только для картинок без отметки этапа: поиск по ней
    # для всей коллекции на жёстком диске с холодным кешем занимает минуты.
    rows = conn.execute(
        """SELECT id FROM images EXCEPT
           SELECT image_id FROM stage_runs WHERE stage = 'tag' AND error IS NULL"""
    ).fetchall()
    has_tags = "SELECT 1 FROM auto_tags WHERE image_id = ? LIMIT 1"
    return {row[0] for row in rows if conn.execute(has_tags, (row[0],)).fetchone() is None}


def searchable_ids(conn: sqlite3.Connection) -> set[int]:
    """Доступные размеченные картинки без исключённых из выдачи."""
    return set(stages.active(conn)) - restricted_ids(conn) - unlabeled_ids(conn)


def parse_query(text: str) -> list[Term]:
    """Пробел — И, «-тег» — НЕ, «a|b» — ИЛИ."""
    terms = []
    for token in text.lower().split():
        negated = len(token) > 1 and token.startswith("-")
        body = token[1:] if negated else token
        names = tuple(part for part in body.split("|") if part)
        if names:
            terms.append(Term(names, negated))
    return terms


def search_ids(conn: sqlite3.Connection, tagger: TaggerConfig, terms: list[Term]) -> set[int]:
    return filter_ids(conn, tagger, terms, searchable_ids(conn))


def filter_ids(
    conn: sqlite3.Connection, tagger: TaggerConfig, terms: list[Term], base: set[int]
) -> set[int]:
    """Отбирает из base подходящие под запрос. base уже без исключённых из выдачи."""
    result = set(base)
    for term in terms:
        matched = _ids_for_names(conn, tagger, term.names)
        result = result - matched if term.negated else result & matched
    return result


def find(conn: sqlite3.Connection, tagger: TaggerConfig, text: str) -> SearchResult:
    terms = parse_query(text)
    ids = search_ids(conn, tagger, terms) if terms else set()
    unknown = unknown_names(conn, terms)
    paths = sorted((stages.live_paths(conn, image_id)[0] for image_id in ids), key=str.lower)
    return SearchResult(paths, unknown)


def _ids_for_names(
    conn: sqlite3.Connection, tagger: TaggerConfig, names: tuple[str, ...]
) -> set[int]:
    marks = ",".join(f":name{i}" for i in range(len(names)))
    params = {**_params(tagger), **{f"name{i}": name for i, name in enumerate(names)}}
    rows = conn.execute(
        f"""SELECT image_id FROM ({_AUTO} AND t.name IN ({marks}))
            UNION SELECT image_id FROM ({_MANUAL} WHERE t.name IN ({marks}))""",
        params,
    )
    return {row[0] for row in rows}


def unknown_names(conn: sqlite3.Connection, terms: list[Term]) -> list[str]:
    return [name for term in terms for name in term.names if not _tag_exists(conn, name)]


def _tag_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM tags WHERE name = ? LIMIT 1", (name,)).fetchone() is not None


def top_tags(
    conn: sqlite3.Connection, tagger: TaggerConfig, count: int
) -> list[tuple[str, str, int]]:
    """Самые частые эффективные теги доступных картинок: (имя, категория, картинок)."""
    visible = searchable_ids(conn)
    return tag_counts(conn, tagger, visible)[:count]


def image_tags(
    conn: sqlite3.Connection, tagger: TaggerConfig, visible: set[int], only: bool = False
) -> dict[int, tuple[tuple[str, str], ...]]:
    """Эффективные теги каждой картинки из visible: image_id → пары (имя, категория).

    only — читать базу по одной картинке: для нескольких это быстрее, чем всю таблицу.
    """
    if only:
        rows = [
            (image_id, tag.name, tag.category)
            for image_id in visible
            for tag in effective_tags(conn, tagger, image_id)
        ]
    else:
        rows = conn.execute(
            f"SELECT image_id, name, category FROM ({_AUTO}) "
            f"UNION ALL SELECT image_id, name, category FROM ({_MANUAL})",
            _params(tagger),
        )
    # Один тег (по имени) считается у картинки один раз; категория — для показа.
    found: dict[int, dict[str, str]] = {}
    for image_id, name, category in rows:
        if image_id in visible:
            found.setdefault(image_id, {})[name] = category
    # Одинаковые пары хранятся в памяти один раз.
    pairs: dict[tuple[str, str], tuple[str, str]] = {}
    return {
        image_id: tuple(pairs.setdefault(pair, pair) for pair in tags.items())
        for image_id, tags in found.items()
    }


def tag_counts(
    conn: sqlite3.Connection, tagger: TaggerConfig, visible: set[int]
) -> list[tuple[str, str, int]]:
    """Все эффективные теги картинок из visible, от частых к редким."""
    tags = image_tags(conn, tagger, visible)
    counter = Counter(pair for found in tags.values() for pair in found)
    ranked = sorted(counter.items(), key=lambda item: (-item[1], item[0]))
    return [(name, category, total) for (name, category), total in ranked]


def resolve_image(conn: sqlite3.Connection, reference: str) -> list[int]:
    """Картинка по пути к файлу или по началу sha256 (от 6 символов)."""
    row = conn.execute(
        "SELECT image_id FROM files WHERE path_key = ?", (normalize_path(reference).lower(),)
    ).fetchone()
    if row:
        return [row[0]]
    prefix = reference.lower()
    if not re.fullmatch(r"[0-9a-f]{6,64}", prefix):
        return []
    rows = conn.execute(
        "SELECT id FROM images WHERE sha256 LIKE ? ORDER BY id LIMIT 10", (prefix + "%",)
    )
    return [row[0] for row in rows]


def stored_tags(
    conn: sqlite3.Connection, model: str, image_id: int
) -> list[tuple[str, str, float]]:
    """Всё записанное моделью, без порогов: (имя, категория, score)."""
    rows = conn.execute(
        """SELECT t.name, t.category, a.score FROM auto_tags a JOIN tags t ON t.id = a.tag_id
           WHERE a.image_id = ? AND a.model = ? ORDER BY a.score DESC, t.name""",
        (image_id, model),
    )
    return [(row["name"], row["category"], row["score"]) for row in rows]


def display_name(name: str) -> str:
    """Подчёркивания показываются пробелами; в коротких смайлах-тегах остаются."""
    keep = len(name) <= 3 or not re.search(r"[^\W\d_]{2}", name)  # две буквы любого алфавита
    return name if keep else name.replace("_", " ")
