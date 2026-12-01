"""Веб-сервер: JSON API, превью, оригиналы и статика из web/.

Слушает только 127.0.0.1. Файлы отдаются по image_id: пути от клиента не принимаются.
Всё, что не входит в выдачу (см. gallery/query.py), для API не существует.
"""

import logging
import os
import subprocess
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from gallery import (
    card,
    catalog,
    clouds,
    query,
    related,
    remove,
    smart,
    stages,
    taste,
    userdata,
)
from gallery.calibrate import suggest
from gallery.config import Config
from gallery.db import connect
from gallery.difficulty_stage import ratings, store_rating
from gallery.jobs import CalibrationJob, UpdateJob
from gallery.library import Library, NotVisible
from gallery.thumbs import thumb_path

log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
PAGE_SIZE = 200
MAX_BATCH = 100_000
WRITE_HEADER = "x-gallery"  # чужая страница не может его добавить без разрешения CORS
MEDIA_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".avif": "image/avif",
}
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'"
    ),
}
PLACEHOLDER = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 320">
<rect width="320" height="320" fill="#24262b"/>
<text x="160" y="168" fill="#8b909a" font-family="sans-serif" font-size="22"
 text-anchor="middle">файл не найден</text></svg>"""

Ids = Annotated[list[int], Field(min_length=1, max_length=MAX_BATCH)]


class TagBody(BaseModel):
    name: str


class RatingBody(BaseModel):
    value: Literal[1, 2, 3] | None


Stars = Annotated[int, Field(ge=0, le=userdata.MAX_STARS)]
StarsFilter = Literal["", "none", "1", "2", "3", "4", "5"]
PROFILE_ROWS = 60  # столько тегов и персонажей показывает «Мой вкус»
REASONS = 5


class FlagsBody(BaseModel):
    stars: Stars | None = None
    hidden: bool | None = None
    drawn: bool | None = None
    note: str | None = None


class BatchTagsBody(BaseModel):
    ids: Ids
    add: list[str] = []
    remove: list[str] = []


class BatchCollectionBody(BaseModel):
    ids: Ids
    collection_id: int
    action: Literal["add", "remove"] = "add"


class BatchFlagsBody(BaseModel):
    ids: Ids
    stars: Stars | None = None
    hidden: bool | None = None
    drawn: bool | None = None


class NameBody(BaseModel):
    name: str


class SmartBody(BaseModel):
    name: str
    params: dict[str, str]


class CloudBody(BaseModel):
    name: str
    tags: Annotated[list[str], Field(max_length=200)]


def create_app(config: Config, warm_up: bool = False) -> FastAPI:
    library = Library(config)
    job = CalibrationJob(config)
    updates = UpdateJob(config)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if warm_up:  # снимок и частоты тегов считаются заранее, не задерживая запуск
            threading.Thread(target=_warm_up, args=(library,), daemon=True).start()
        yield
        library.close()

    app = FastAPI(title="anime-gallery", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.library, app.state.job, app.state.updates = library, job, updates
    _add_protection(app)
    _add_errors(app)
    _add_image_routes(app, library)
    _add_edit_routes(app, library)
    _add_collection_routes(app, library)
    _add_cloud_routes(app, library)
    _add_smart_routes(app, library)
    _add_discovery_routes(app, library)
    _add_calibration_routes(app, library, job)
    _add_update_routes(app, updates)
    app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
    return app


def _warm_up(library: Library) -> None:
    try:
        library.tag_counts()
    except Exception:  # не мешает работе: запросы посчитают всё сами
        log.exception("подготовка данных")


def _add_protection(app: FastAPI) -> None:
    @app.middleware("http")
    async def protect(request: Request, call_next):
        if request.method not in ("GET", "HEAD") and request.headers.get(WRITE_HEADER) != "1":
            return JSONResponse({"detail": "запрос не из интерфейса"}, status_code=403)
        response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        if "cache-control" not in response.headers:
            response.headers["Cache-Control"] = "no-cache"
        return response

    # Защита от DNS rebinding: чужое имя, указывающее на 127.0.0.1, не принимается.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])


def _add_errors(app: FastAPI) -> None:
    def handler(status: int, text: str | None = None):
        async def handle(request: Request, error: Exception) -> JSONResponse:
            return JSONResponse({"detail": text or str(error)}, status_code=status)

        return handle

    app.add_exception_handler(NotVisible, handler(404, "картинка не найдена"))
    app.add_exception_handler(userdata.NameTaken, handler(409))
    app.add_exception_handler(userdata.InvalidInput, handler(400))


def parse_filters(
    q: str = "",
    folder: str = "",
    levels: str = "",
    level_min: int | None = None,
    level_max: int | None = None,
    diff_min: float | None = None,
    diff_max: float | None = None,
    lines_min: float | None = None,
    lines_max: float | None = None,
    tone_min: float | None = None,
    tone_max: float | None = None,
    subject_min: float | None = None,
    subject_max: float | None = None,
    kind: Literal["", "drawing", "photo", "pixel_art"] = "",
    mono: bool = False,
    stars: StarsFilter = "",
    hide_drawn: bool = False,
    show_hidden: bool = False,
    hide_unsuitable: bool = False,
    collection: int | None = None,
    unlabeled: bool = False,
    cloud: int | None = None,
    cloud_ranked: bool = True,
    suggest: int | None = None,
) -> catalog.Filters:
    bounds = {
        "difficulty": (diff_min, diff_max),
        "lines": (lines_min, lines_max),
        "tone": (tone_min, tone_max),
        "subject": (subject_min, subject_max),
    }
    return catalog.Filters(
        q=q,
        folder=folder,
        levels=_levels(levels, level_min, level_max),
        ranges=tuple(
            (name, 0.0 if low is None else low, 100.0 if high is None else high)
            for name, (low, high) in bounds.items()
            if low is not None or high is not None
        ),
        kind=kind,
        mono=mono,
        stars=stars,
        hide_drawn=hide_drawn,
        show_hidden=show_hidden,
        hide_unsuitable=hide_unsuitable,
        collection=collection,
        unlabeled=unlabeled,
        cloud=cloud,
        cloud_ranked=cloud_ranked,
        suggest=suggest,
    )


def _levels(text: str, low: int | None, high: int | None) -> frozenset[int]:
    """Список «1,2» и границы level_min / level_max; вместе — пересечение."""
    try:
        listed = {int(part) for part in text.split(",") if part}
    except ValueError as error:
        raise HTTPException(422, "levels: числа через запятую") from error
    if low is None and high is None:
        return frozenset(listed)
    between = set(range(low or 1, (high or 5) + 1))
    result = listed & between if listed else between
    return frozenset(result or {0})  # пустое пересечение не должно значить «все»


FiltersParam = Annotated[catalog.Filters, Depends(parse_filters)]


class SavedFilters(BaseModel):
    """Что может храниться в умной коллекции: фильтры и сортировка, как в адресе страницы."""

    model_config = ConfigDict(extra="forbid")

    q: str = Field("", max_length=2000)
    levels: str = ""
    diff_min: float | None = None
    diff_max: float | None = None
    lines_min: float | None = None
    lines_max: float | None = None
    tone_min: float | None = None
    tone_max: float | None = None
    subject_min: float | None = None
    subject_max: float | None = None
    kind: Literal["", "drawing", "photo", "pixel_art"] = ""
    mono: bool = False
    stars: StarsFilter = ""
    hide_drawn: bool = False
    show_hidden: bool = False
    hide_unsuitable: bool = False
    collection: int | None = None
    cloud: int | None = None
    sort: Literal[catalog.SORTS] | None = None
    order: Literal["asc", "desc"] | None = None
    seed: int | None = None


def _thumb_url(item: catalog.Item) -> str:
    return f"/thumbs/{item.id}?v={item.sha256[:12]}"


def _brief(item: catalog.Item, flags: catalog.Flags) -> dict:
    return {
        "id": item.id,
        "thumb": _thumb_url(item),
        "w": item.width,
        "h": item.height,
        "difficulty": item.scores.get("difficulty"),
        "level": item.level,
        "flags": {"stars": flags.stars, "hidden": flags.hidden, "drawn": flags.drawn},
    }


def _briefs(library: Library, items: list[catalog.Item]) -> list[dict]:
    with library.lock:
        flags = catalog.load_flags(library.conn)
    return [_brief(item, flags.get(item.id, catalog.Flags())) for item in items]


def _placeholder() -> Response:
    return Response(
        PLACEHOLDER,
        media_type="image/svg+xml",
        headers={"Cache-Control": "no-store", "X-Gallery-Missing": "1"},
    )


def _add_image_routes(app: FastAPI, library: Library) -> None:
    @app.get("/api/images")
    def images(
        filters: FiltersParam,
        sort: Literal[catalog.SORTS] = "added",
        order: Literal["asc", "desc"] = "asc",
        seed: int = 0,
        then: Literal["taste"] | None = None,
        cursor: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=PAGE_SIZE)] = PAGE_SIZE,
    ) -> dict:
        found = library.listing(filters, sort, order == "desc", seed, then)
        end = cursor + limit
        terms = query.parse_query(filters.q)
        with library.lock:
            unknown = query.unknown_names(library.conn, terms)
        items = _briefs(library, found[cursor:end])
        if filters.cloud is not None:
            matched = library.cloud_matches(filters.cloud)
            items = [{**item, "matched": matched.get(item["id"])} for item in items]
        if filters.suggest is not None or "taste" in (sort, then):
            items = _with_reasons(library, items, filters.suggest)
        return {
            "items": items,
            "total": len(found),
            "next_cursor": end if end < len(found) else None,
            "unknown": unknown,
        }

    @app.get("/api/image-ids")
    def image_ids(
        filters: FiltersParam,
        sort: Literal[catalog.SORTS] = "added",
        order: Literal["asc", "desc"] = "asc",
        seed: int = 0,
        then: Literal["taste"] | None = None,
        start: Annotated[int, Query(ge=0)] = 0,
        end: Annotated[int, Query(ge=0)] = 0,
    ) -> dict:
        """id по позициям в выдаче [start, end): выделение диапазоном и рамкой."""
        found = library.listing(filters, sort, order == "desc", seed, then)
        return {"ids": [item.id for item in found[start : min(end, start + MAX_BATCH)]]}

    @app.get("/api/images/{image_id}")
    def image(image_id: int) -> dict:
        return _card(library, image_id)

    @app.delete("/api/images/{image_id}")
    def delete_image(image_id: int) -> dict:
        """Окончательно: файлы в корнях, превью и все данные картинки. Подтверждает клиент."""
        item = library.item(image_id)
        try:
            with library.lock:
                removed = remove.delete_files(library.conn, library.config, image_id)
        except remove.RemoveError as error:
            raise HTTPException(409, str(error)) from error
        library.edit_tags([image_id], lambda conn, i: remove.drop_image(conn, i))
        remove.delete_thumb(library.config, item.sha256)
        return {"deleted": True, "files": removed}

    @app.get("/api/images/{image_id}/similar")
    def similar(image_id: int, count: Annotated[int, Query(ge=1, le=100)] = 24) -> dict:
        library.item(image_id)
        found = catalog.similar(library.snapshot(), image_id, count)
        briefs = _briefs(library, [item for item, _ in found])
        return {
            "items": [
                {**brief, "distance": distance}
                for brief, (_, distance) in zip(briefs, found, strict=True)
            ]
        }

    @app.get("/api/images/{image_id}/similar-tags")
    def similar_tags(image_id: int, count: Annotated[int, Query(ge=1, le=100)] = 24) -> dict:
        return {"items": _similar_tags(library, image_id, count)}

    @app.get("/api/images/{image_id}/file")
    def original(image_id: int) -> Response:
        library.item(image_id)
        with library.lock:
            paths = stages.live_paths(library.conn, image_id)
        path = next((p for p in paths if os.path.isfile(p)), None)
        if path is None:
            return _placeholder()
        media = MEDIA_TYPES.get(os.path.splitext(path)[1].lower(), "application/octet-stream")
        return FileResponse(path, media_type=media)

    @app.get("/thumbs/{image_id}")
    def thumb(image_id: int) -> Response:
        path = thumb_path(library.config.thumbs_dir, library.item(image_id).sha256)
        if not path.is_file():
            return _placeholder()
        return FileResponse(
            path, media_type="image/webp", headers={"Cache-Control": "private, max-age=86400"}
        )

    @app.get("/api/tags")
    def tags(prefix: str = "", limit: Annotated[int, Query(ge=1, le=100)] = 20) -> dict:
        return {"tags": _suggest_tags(library, prefix, limit)}

    @app.get("/api/tags/available")
    def available_tags(filters: FiltersParam, prefix: str = "") -> dict:
        """Все теги текущей выдачи, от частых к редким: что ещё можно добавить в фильтр."""
        return {"tags": _available_tags(library, filters, prefix)}

    @app.get("/api/stats")
    def stats() -> dict:
        return _stats(library)

    @app.post("/api/open/{image_id}")
    def open_in_explorer(image_id: int) -> dict:
        library.item(image_id)
        with library.lock:
            paths = stages.live_paths(library.conn, image_id)
        path = next((p for p in paths if os.path.isfile(p)), None)
        if path is None:
            raise HTTPException(404, "файл не найден на диске")
        reveal(path)
        return {"ok": True}


def reveal(path: str) -> None:
    """Проводник с выделенным файлом. Кавычка в имени файла Windows невозможна."""
    windows_path = path.replace("/", "\\")
    subprocess.Popen(f'explorer.exe /select,"{windows_path}"')


def _suggest_tags(library: Library, prefix: str, limit: int) -> list[dict]:
    """Сначала теги, начинающиеся с prefix, затем с таким началом слова; внутри — частые."""
    needle = _needle(prefix)
    with library.lock:
        counts = list(library.tag_counts().items())
    found = []
    for (name, category), count in counts:
        rank = _match_rank(name, needle)
        if rank is not None:
            found.append((rank, -count, name, category))
    return [
        _tag_entry(name, category, -count) for _, count, name, category in sorted(found)[:limit]
    ]


def _available_tags(library: Library, filters: catalog.Filters, prefix: str) -> list[dict]:
    """Уже выбранные теги не повторяются: они есть у всей выдачи."""
    needle = _needle(prefix)
    chosen = {
        term.names[0]
        for term in query.parse_query(filters.q)
        if not term.negated and len(term.names) == 1
    }
    with library.lock:
        shown = {item.id for item in library.listing(filters, "added", False, 0)}
        counts = list(library.tag_counts_within(shown).items())
    found = sorted(
        (-count, name, category)
        for (name, category), count in counts
        if name not in chosen and _match_rank(name, needle) is not None
    )
    return [_tag_entry(name, category, -count) for count, name, category in found]


def _needle(prefix: str) -> str:
    return "_".join(prefix.lower().split())


def _match_rank(name: str, needle: str) -> int | None:
    """0 — имя начинается с needle, 1 — так начинается слово в нём, None — не подходит."""
    if name.startswith(needle):
        return 0
    return 1 if f"_{needle}" in name or f"({needle}" in name else None


def _tag_entry(name: str, category: str, count: int) -> dict:
    return {"name": name, "display": query.display_name(name), "category": category, "count": count}


def _stats(library: Library) -> dict:
    with library.lock:
        snapshot = library.snapshot()
        items = {i: snapshot.items[i] for i in snapshot.labeled}
        unlabeled = len(snapshot.unlabeled)
        flags = [f for i, f in catalog.load_flags(library.conn).items() if i in items]
        rated = sum(1 for i in ratings(library.conn) if i in items)
    levels = {level: 0 for level in range(1, 6)}
    for item in items.values():
        if item.level:
            levels[item.level] += 1
    return {
        "images": len(items),
        "unlabeled": unlabeled,
        "scored": sum(levels.values()),
        "levels": levels,
        "rated": rated,
        "min_ratings": library.config.difficulty.min_ratings,
        "starred": sum(f.stars > 0 for f in flags),
        "hidden": sum(f.hidden for f in flags),
        "drawn": sum(f.drawn for f in flags),
    }


def _add_edit_routes(app: FastAPI, library: Library) -> None:
    tagger = library.config.tagger

    def edit_one(image_id: int, change) -> dict:
        library.item(image_id)
        library.edit_tags([image_id], change)
        # Ручной тег мог исключить картинку из выдачи: тогда карточки больше нет.
        with library.lock:
            if image_id not in library.snapshot().items:
                return {"removed": True}
            return _card(library, image_id)

    @app.post("/api/images/{image_id}/tags")
    def add_tag(image_id: int, body: TagBody) -> dict:
        return edit_one(image_id, lambda conn, i: userdata.add_tag(conn, i, body.name))

    @app.delete("/api/images/{image_id}/tags")
    def remove_tag(image_id: int, name: str) -> dict:
        return edit_one(image_id, lambda conn, i: userdata.remove_tag(conn, tagger, i, name))

    @app.delete("/api/images/{image_id}/blocks")
    def unblock_tag(image_id: int, name: str) -> dict:
        return edit_one(image_id, lambda conn, i: userdata.unblock_tag(conn, i, name))

    @app.put("/api/images/{image_id}/rating")
    def set_rating(image_id: int, body: RatingBody) -> dict:
        with library.writing() as conn:
            library.item(image_id)
            if body.value is None:
                userdata.clear_rating(conn, image_id)
            else:
                store_rating(conn, image_id, body.value)
            total = sum(1 for i in ratings(conn) if i in library.snapshot().items)
        return {"rating": body.value, "total": total}

    @app.put("/api/images/{image_id}/flags")
    def set_flags(image_id: int, body: FlagsBody) -> dict:
        with library.writing() as conn:
            library.item(image_id)
            userdata.set_flags(conn, image_id, body.model_dump(exclude_none=True))
        with library.lock:
            return card.flags_dict(catalog.load_flags(library.conn).get(image_id, catalog.Flags()))

    @app.post("/api/batch/tags")
    def batch_tags(body: BatchTagsBody) -> dict:
        added = [userdata.normalize_tag(name) for name in body.add]

        def change(conn, image_id: int) -> None:
            for name in body.remove:
                userdata.remove_tag(conn, tagger, image_id, name)
            for name in added:
                userdata.add_tag(conn, image_id, name)

        ids = library.visible(body.ids)
        library.edit_tags(ids, change)
        return {"changed": len(ids), "removed": len(ids) - len(library.visible(ids))}

    @app.post("/api/batch/flags")
    def batch_flags(body: BatchFlagsBody) -> dict:
        changes = body.model_dump(exclude_none=True, exclude={"ids"})
        with library.writing() as conn:
            ids = library.visible(body.ids)
            for image_id in ids:
                userdata.set_flags(conn, image_id, changes)
        return {"changed": len(ids)}

    @app.post("/api/batch/collection")
    def batch_collection(body: BatchCollectionBody) -> dict:
        with library.writing() as conn:
            _require_collection(conn, body.collection_id)
            ids = library.visible(body.ids)
            if body.action == "add":
                userdata.add_to_collection(conn, body.collection_id, ids)
            else:
                userdata.remove_from_collection(conn, body.collection_id, ids)
        return {"changed": len(ids)}


def _require_collection(conn, collection: int) -> None:
    if not userdata.has_collection(conn, collection):
        raise HTTPException(404, "коллекция не найдена")


def _add_collection_routes(app: FastAPI, library: Library) -> None:
    @app.get("/api/collections")
    def collections() -> dict:
        with library.lock:
            visible = library.snapshot().labeled
            return {"collections": userdata.list_collections(library.conn, visible)}

    @app.post("/api/collections", status_code=201)
    def create(body: NameBody) -> dict:
        with library.writing() as conn:
            return {"id": userdata.create_collection(conn, body.name)}

    @app.patch("/api/collections/{collection}")
    def rename(collection: int, body: NameBody) -> dict:
        with library.writing() as conn:
            _require_collection(conn, collection)
            userdata.rename_collection(conn, collection, body.name)
        return {"ok": True}

    @app.delete("/api/collections/{collection}")
    def delete(collection: int) -> dict:
        with library.writing() as conn:
            _require_collection(conn, collection)
            userdata.delete_collection(conn, collection)
        return {"ok": True}


def _require_cloud(conn, cloud: int) -> None:
    if clouds.get_tags(conn, cloud) is None:
        raise HTTPException(404, "облако не найдено")


def _list_clouds(library: Library) -> list[dict]:
    """Число картинок — во всей галерее, без учёта фильтров."""
    with library.lock:
        found = clouds.load_all(library.conn)
        if not found:
            return []  # индекс тегов строится долго: без облаков он здесь не нужен
        index = library.tag_index()
        return [{**item, "count": len(clouds.matches(index, item["tags"]))} for item in found]


def _add_cloud_routes(app: FastAPI, library: Library) -> None:
    @app.get("/api/clouds")
    def list_clouds() -> dict:
        return {"clouds": _list_clouds(library)}

    @app.post("/api/clouds", status_code=201)
    def create(body: CloudBody) -> dict:
        with library.writing() as conn:
            return {"id": clouds.create(conn, body.name, body.tags)}

    @app.put("/api/clouds/{cloud}")
    def change(cloud: int, body: CloudBody) -> dict:
        with library.writing() as conn:
            _require_cloud(conn, cloud)
            clouds.update(conn, cloud, body.name, body.tags)
        return {"ok": True}

    @app.delete("/api/clouds/{cloud}")
    def delete(cloud: int) -> dict:
        with library.writing() as conn:
            _require_cloud(conn, cloud)
            clouds.delete(conn, cloud)
        return {"ok": True}


def _card(library: Library, image_id: int) -> dict:
    """Карточка и объяснение, чем картинка близка к любимым."""
    with library.lock:
        found = card.build_card(library.conn, library.config, library.item(image_id))
        profile = library.taste_profile()
        # Без профиля индекс тегов не нужен: он строится долго.
        pairs = library.tag_index().get(image_id, ()) if profile.tags else ()
    matched = taste.matched_tags(profile, pairs)[:REASONS]
    return {**found, "taste": [_profile_entry(tag, profile.size) for tag in matched]}


def _profile_entry(tag: taste.ProfileTag, size: int) -> dict:
    return {
        "name": tag.name,
        "display": query.display_name(tag.name),
        "category": tag.category,
        "images": tag.images,
        "samples": size,
        "share": tag.share,
        "base_share": tag.base_share,
        "ratio": tag.ratio,
    }


def _reason_names(profile: taste.Profile, pairs: tuple[tuple[str, str], ...]) -> list[str]:
    return [query.display_name(t.name) for t in taste.matched_tags(profile, pairs)[:REASONS]]


def _with_reasons(library: Library, items: list[dict], collection: int | None) -> list[dict]:
    """why — теги, из-за которых картинка предложена или стоит выше в «может понравиться»."""
    with library.lock:
        profile = (
            library.taste_profile()
            if collection is None
            else library.collection_profile(collection)
        )
        if not profile.tags:
            return items
        index = library.tag_index()
        return [
            {**item, "why": _reason_names(profile, index.get(item["id"], ()))} for item in items
        ]


def _similar_tags(library: Library, image_id: int, count: int) -> list[dict]:
    with library.lock:
        library.item(image_id)
        found = related.similar_by_tags(library.tag_index(), library.tag_counts(), image_id, count)
        items = [library.item(similar.image_id) for similar in found]
    return [
        {
            **brief,
            "similarity": similar.similarity,
            "shared": [query.display_name(name) for name, _ in similar.shared[:REASONS]],
        }
        for brief, similar in zip(_briefs(library, items), found, strict=True)
    ]


def _taste(library: Library) -> dict:
    with library.lock:
        profile = library.taste_profile()
    ranked = profile.ranked()
    groups = {
        "characters": [t for t in ranked if t.category == "character"],
        "tags": [t for t in ranked if t.category != "character"],
    }
    return {
        "liked": profile.size,
        "required": taste.MIN_LIKED,
        **{
            key: [_profile_entry(tag, profile.size) for tag in tags[:PROFILE_ROWS]]
            for key, tags in groups.items()
        },
    }


def _characters(library: Library) -> list[dict]:
    with library.lock:
        flags = catalog.load_flags(library.conn)
        found = related.characters(
            library.tag_index(),
            {i: f.stars for i, f in flags.items()},
            {i for i, f in flags.items() if f.hidden},
        )
        covers = [library.item(c.cover) for c in found]
    return [
        {
            "name": c.name,
            "display": query.display_name(c.name),
            "count": c.count,
            "liked": c.liked,
            "thumb": _thumb_url(cover),
        }
        for c, cover in zip(found, covers, strict=True)
    ]


def _add_discovery_routes(app: FastAPI, library: Library) -> None:
    @app.get("/api/taste")
    def taste_profile() -> dict:
        return _taste(library)

    @app.get("/api/characters")
    def characters() -> dict:
        return {"characters": _characters(library)}


def _saved_filters(params: dict[str, str]) -> catalog.Filters:
    """Фильтры из сохранённых параметров; всё лишнее и неверное отклоняется."""
    try:
        found = SavedFilters.model_validate(params)
    except ValidationError as error:
        names = ", ".join(str(e["loc"][0]) for e in error.errors())
        raise userdata.InvalidInput(f"такой фильтр сохранить нельзя: {names}") from error
    return parse_filters(**found.model_dump(exclude={"sort", "order", "seed"}))


def _list_smart(library: Library) -> list[dict]:
    with library.lock:
        return [
            {**item, "count": library.count(_saved_filters(item["params"]))}
            for item in smart.load_all(library.conn)
        ]


def _require_smart(conn, number: int) -> None:
    if not smart.exists(conn, number):
        raise HTTPException(404, "умная коллекция не найдена")


def _add_smart_routes(app: FastAPI, library: Library) -> None:
    @app.get("/api/smart")
    def list_smart() -> dict:
        return {"smart": _list_smart(library)}

    @app.post("/api/smart", status_code=201)
    def create(body: SmartBody) -> dict:
        params = {key: value for key, value in body.params.items() if value}
        _saved_filters(params)  # проверка до записи
        with library.writing() as conn:
            return {"id": smart.create(conn, body.name, params)}

    @app.patch("/api/smart/{number}")
    def rename(number: int, body: NameBody) -> dict:
        with library.writing() as conn:
            _require_smart(conn, number)
            smart.rename(conn, number, body.name)
        return {"ok": True}

    @app.delete("/api/smart/{number}")
    def delete(number: int) -> dict:
        with library.writing() as conn:
            _require_smart(conn, number)
            smart.delete(conn, number)
        return {"ok": True}


def _add_calibration_routes(app: FastAPI, library: Library, job: CalibrationJob) -> None:
    @app.get("/api/rate-suggest")
    def rate_suggest(count: Annotated[int, Query(ge=1, le=100)] = 20) -> dict:
        # Подбор долгий и только читает: своё соединение не задерживает остальные запросы.
        conn = connect(library.config.db_path)
        try:
            rows = suggest(conn, count)
        finally:
            conn.close()
        return {"ids": library.visible([row.image_id for row in rows])}

    @app.post("/api/calibrate", status_code=202)
    def start() -> dict:
        if not job.start():
            raise HTTPException(409, "калибровка уже идёт")
        return job.status()

    @app.get("/api/calibrate")
    def status() -> dict:
        return job.status()


def _add_update_routes(app: FastAPI, updates: UpdateJob) -> None:
    # Изменения от update сервер замечает сам: это чужие коммиты (см. library.py).
    @app.post("/api/update", status_code=202)
    def start() -> dict:
        if not updates.start():
            raise HTTPException(409, "обновление уже идёт")
        return updates.status()

    @app.get("/api/update")
    def status() -> dict:
        return updates.status()


def serve(config: Config, port: int) -> None:
    import uvicorn

    app = create_app(config, warm_up=True)
    uvicorn.run(app, host=config.server.host, port=port, log_level="warning")
