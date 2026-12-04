"""FastAPI app serving the pantry search UI and its JSON API.

Runs locally against the SQLite database built by `pantry index`. Connections
are per-request and read-only, so the app can stay up while a re-index runs.
"""

from __future__ import annotations

import contextlib
import re
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException
from fastapi import Path as PathParam
from fastapi import Query as Q
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .. import db, edits, mealie, prune, shopping
from ..config import db_path
from ..images import load_image, version_tag
from ..jobs import (
    browse_roots,
    diagnose,
    diagnose_empty,
    inspect_folder,
    list_directories,
    manager,
)
from ..models import display_title, split_steps
from ..parse.classify import difficulty
from ..parse.metric import convert_text, to_metric_line
from ..parse.scale import scale_line, scale_servings, servings_base, split_amount
from ..parse.timing import find_timers
from ..search import (
    Query,
    facet_counts,
    get_recipe,
    search,
    suggest_ingredients,
)
from ..watch import ENV_AUTO_INDEX, LibraryWatcher

STATIC_DIR = Path(__file__).parent / "static"

# Pages are revalidated for the same reason the static files are: they are
# read off local disk, so caching buys nothing and a stale copy costs an
# afternoon of wondering why an edit did not appear.
NO_CACHE = {"Cache-Control": "no-cache"}

# A recipe's text comes out of a book nobody here vetted, so the page is
# written to escape it — and this is the second line, for the sink that gets
# missed. `script-src 'self'` without 'unsafe-inline' is what actually stops an
# injected event handler, which is why the page scripts live in .js files
# rather than inline. Inline *styles* are still allowed: they cannot execute,
# and the pages lean on style attributes for layout.
CONTENT_SECURITY_POLICY = "; ".join([  # noqa: FLY002 — one directive per line
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data:",
    "connect-src 'self'",
    "base-uri 'none'",
    "form-action 'none'",
    "frame-ancestors 'none'",
    "object-src 'none'",
])

SECURITY_HEADERS = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}



def _page(name: str) -> FileResponse:
    return FileResponse(STATIC_DIR / name, headers=NO_CACHE)



@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Migrate an existing database before serving it.

    Search uses read-only connections, which never run the schema, so a table
    added in a newer version would otherwise be missing until something
    happened to write.
    """
    target = Path(db_path())
    if target.exists():
        db.connect(target).close()
    # Automatic indexing lives as long as the app. It is per-process, like the
    # job manager it drives — one more reason the app runs as a single worker.
    watcher.start()
    try:
        yield
    finally:
        watcher.stop()


watcher = LibraryWatcher(manager, db_path)

app = FastAPI(title="Pantry Chef", docs_url="/api/docs", redoc_url=None,
              lifespan=_lifespan)


@app.middleware("http")
async def add_security_headers(request, call_next):
    """Apply the security headers to every response, including errors."""
    response = await call_next(request)
    for header, value in SECURITY_HEADERS.items():
        response.headers.setdefault(header, value)
    return response


def get_conn() -> sqlite3.Connection:
    """Open the database for one request."""
    target = db_path()
    if not Path(target).exists():
        raise HTTPException(
            status_code=503,
            detail=f"no database at {target} — run: python -m pantry_chef index <folder>",
        )
    return db.connect(target, read_only=True)


def get_writable_conn() -> sqlite3.Connection:
    """Open the database for writing, creating it if this is a first run.

    The library page has to work before any database exists -- that is what it
    is for -- so unlike the search endpoints it never 503s on a missing file.
    """
    return db.connect(db_path())


class SearchRequest(BaseModel):
    """What the UI sends when the user hits search."""

    have: list[str] = Field(default_factory=list)
    max_minutes: int | None = None
    max_missing: int = 3
    without: list[str] = Field(default_factory=list)
    text: str = ""
    title: str = ""
    author: str = ""
    book: str = ""
    meals: list[str] = Field(default_factory=list)
    cuisines: list[str] = Field(default_factory=list)
    diets: list[str] = Field(default_factory=list)
    free_from: list[str] = Field(default_factory=list)
    strict_diet: bool = False
    favourites_only: bool = False
    sort: str = "best"
    require_timed: bool = False
    allow_long_wait: bool = True
    limit: int = 40
    offset: int = 0


_HAS_AMOUNT = re.compile(r"[\d½⅓⅔¼¾⅕⅖⅗⅘⅙⅚⅛⅜⅝⅞]")
# "1. Preheat the oven" — a method step the extractor filed as an ingredient.
# It has no amount to adjust, so it gets no "not adjusted" warning either.
_NUMBERED_STEP = re.compile(r"^\s*\d+[.)]\s")


def _ingredient_json(item, *, metric: bool = False, scale: float = 1.0) -> dict:
    line = item.raw or item.display
    shown = to_metric_line(line) if metric else line
    scaled = False
    if scale != 1:
        shown, scaled = scale_line(shown, scale)
    amount, rest = split_amount(shown)
    return {
        "canonical": item.canonical,
        "display": item.display,
        "line": shown,
        "original": line,
        # The same line cut in two for the recipe page's amount column; the
        # amount is empty when the line has no plain leading amount.
        "amount": amount,
        "item": rest,
        "have": item.have,
        "staple": item.is_staple,
        # An amount the scaler could not read is left as the book wrote it; say
        # so, rather than let an unscaled number pass for a scaled one.
        "unscaled": (scale != 1 and not scaled and bool(_HAS_AMOUNT.search(shown))
                     and not _NUMBERED_STEP.match(shown)),
    }


def _result_json(result, *, full: bool = False, metric: bool = False,
                 scale: float = 1.0) -> dict:
    data = {
        "id": result.recipe_id,
        "title": display_title(result.title),
        "title_original": result.title,
        "book": result.book_title or Path(result.book_path).name,
        "book_path": result.book_path,
        "section": result.section,
        "servings": result.servings,
        "page": result.page,
        "total_minutes": result.total_minutes,
        "active_minutes": result.active_minutes,
        "time_source": result.time_source,
        "time_is_estimate": result.time_source not in ("label", "labels-summed", "edited"),
        "has_long_wait": result.has_long_wait,
        "confidence": round(result.confidence, 2),
        "meals": result.meals,
        "cuisine": result.cuisine,
        "diets": result.diets,
        "allergens": result.allergens,
        "diet_caveats": result.diet_caveats,
        "n_unknown": result.n_unknown,
        "is_favourite": result.is_favourite,
        "has_image": bool(result.image_ref),
        "image_url": _image_url(result),
        "thumb_url": _image_url(result, thumb=True),
        "n_core": result.n_core,
        "n_matched": result.n_matched,
        "coverage": round(result.coverage, 3),
        "score": round(result.score, 1),
        "missing": [_ingredient_json(i, metric=metric) for i in result.missing],
        "ingredients": [_ingredient_json(i, metric=metric) for i in result.ingredients],
    }
    if full:
        steps = split_steps(result.instructions)
        data["instructions"] = (
            convert_text(result.instructions) if metric else result.instructions)
        data["steps"] = [convert_text(s) if metric else s for s in steps]
        # Timers are found in the steps as sent, so their offsets line up.
        data["step_timers"] = [find_timers(s) for s in data["steps"]]
        data["difficulty"] = difficulty(
            len(result.ingredients), len(steps),
            result.total_minutes, result.instructions)
        data["scale"] = scale
        data["servings_base"] = servings_base(result.servings)
        data["servings_scaled"] = scale_servings(result.servings, scale)
        data["ingredients"] = [_ingredient_json(i, metric=metric, scale=scale)
                               for i in result.ingredients]
    return data


def _image_url(result: Any, *, thumb: bool = False) -> str | None:
    """Where the recipe's photo is served, or None when the book has none."""
    if not result.image_ref:
        return None
    tag = version_tag(result.book_path, result.image_ref)
    size = "&size=thumb" if thumb else ""
    return f"/api/recipe/{result.recipe_id}/image?v={tag}{size}"


@app.post("/api/search")
def api_search(request: SearchRequest) -> JSONResponse:
    """Rank recipes against a pantry and a time budget."""
    conn = get_conn()
    try:
        query = Query(
            have=request.have,
            max_minutes=request.max_minutes,
            max_missing=request.max_missing,
            without=request.without,
            text=request.text,
            title=request.title,
            author=request.author,
            book=request.book,
            meals=request.meals,
            cuisines=request.cuisines,
            diets=request.diets,
            free_from=request.free_from,
            strict_diet=request.strict_diet,
            favourites_only=request.favourites_only,
            sort=request.sort,
            require_timed=request.require_timed,
            allow_long_wait=request.allow_long_wait,
            limit=max(1, min(request.limit, 200)),
            offset=max(0, request.offset),
        )
        results, info = search(conn, query)

        # Facets describe what is on screen, so they are counted against the
        # query that actually produced these results. When nothing matched
        # exactly the search widens the shopping-list tolerance and returns the
        # wider set; counting the original query would then report zero of
        # everything underneath a page full of results.
        effective = query
        if info.get("relaxed_to") is not None:
            effective = replace(query, max_missing=info["relaxed_to"])

        on_list = {entry["id"] for entry in shopping.entries(conn)}
        return JSONResponse({
            "results": [{**_result_json(r), "on_list": r.recipe_id in on_list}
                        for r in results],
            "facets": facet_counts(conn, effective),
            "pantry": info["pantry"],
            "unknown": info["unknown"],
            "relaxed_to": info.get("relaxed_to"),
            "duplicates_collapsed": info.get("duplicates_collapsed", 0),
        })
    finally:
        conn.close()


@app.get("/api/recipe/{recipe_id}")
def api_recipe(recipe_id: int, have: str = Q(default="", max_length=2000),
               units: str = Q(default="metric"),
               scale: float = Q(default=1.0, gt=0, le=20)) -> JSONResponse:
    """One recipe in full, including its method.

    `have` carries the caller's pantry so the ingredient list can show what is
    already in the kitchen rather than marking everything as missing. `scale`
    multiplies the ingredient amounts — 2 for twice the servings. The method is
    left as written: its times and pan sizes do not scale the same way.
    """
    conn = get_conn()
    try:
        pantry = [p.strip() for p in have.split(",") if p.strip()]
        recipe = get_recipe(conn, recipe_id, have=pantry)
        if not recipe:
            raise HTTPException(status_code=404, detail="no such recipe")
        data = _result_json(recipe, full=True, metric=(units != "original"), scale=scale)
        data["edit"] = edits.state(conn, recipe_id)
        on_list = shopping.scale_on_list(conn, recipe_id)
        data["shopping"] = {"scale": on_list} if on_list is not None else None
        data["mealie"] = _mealie_state(conn, recipe_id)
        return JSONResponse(data)
    finally:
        conn.close()


# --- correcting a recipe by hand ------------------------------------------------

class RecipeEdit(BaseModel):
    """The fields a correction may change. Omitted fields are left alone."""

    title: str | None = Field(default=None, max_length=edits.MAX_TITLE)
    servings: str | None = Field(default=None, max_length=edits.MAX_SERVINGS)
    total_minutes: int | None = Field(default=None, ge=1, le=edits.MAX_MINUTES)
    ingredients: list[str] | None = Field(default=None, max_length=edits.MAX_LINES)
    instructions: str | None = Field(default=None, max_length=edits.MAX_METHOD)


@app.get("/api/recipe/{recipe_id}/edit")
def api_recipe_editor(recipe_id: int) -> JSONResponse:
    """The recipe's editable fields now, the book's version, and what differs."""
    conn = get_conn()
    try:
        form = edits.editor(conn, recipe_id)
    finally:
        conn.close()
    if form is None:
        raise HTTPException(status_code=404, detail="no such recipe")
    return JSONResponse(form)


@app.put("/api/recipe/{recipe_id}/edit")
def api_save_recipe_edit(recipe_id: int, request: RecipeEdit) -> JSONResponse:
    """Correct a recipe. Search, filters and allergens follow at once."""
    conn = get_writable_conn()
    try:
        saved = edits.save(conn, recipe_id, request.model_dump(exclude_unset=True))
    except edits.EditError as err:
        raise HTTPException(status_code=422, detail=str(err)) from None
    finally:
        conn.close()
    if saved is None:
        raise HTTPException(status_code=404, detail="no such recipe")
    return JSONResponse({"id": recipe_id, "changed": saved.changed, "folded": saved.folded})


@app.delete("/api/recipe/{recipe_id}/edit")
def api_revert_recipe_edit(recipe_id: int) -> JSONResponse:
    """Put the book's version back."""
    conn = get_writable_conn()
    try:
        found = edits.revert(conn, recipe_id)
    finally:
        conn.close()
    if not found:
        raise HTTPException(status_code=404, detail="no such recipe")
    return JSONResponse({"id": recipe_id, "changed": []})


@app.get("/api/complete")
def api_complete(field: str = Q(default="title"),
                 q: str = Q(default="", max_length=120),
                 limit: int = Q(default=8, ge=1, le=200)) -> JSONResponse:
    """Autocomplete for the by-name search fields, drawn from the library.

    Every suggestion is a value that actually exists in the index, so picking
    one cannot produce an empty result — which is the point, given the spelling
    of a name like "Bulsiewicz" is exactly what a person cannot guess.
    """
    # An empty query is the dropdown being opened to browse. A single letter is
    # someone mid-word, and answering that is noise.
    text = q.strip()
    if len(text) == 1:
        return JSONResponse([])

    conn = get_conn()
    try:
        if field == "author":
            rows = db.complete_authors(conn, text, limit)
        elif field == "book":
            rows = db.complete_book_titles(conn, text, limit)
        else:
            rows = [(display_title(t), n) for t, n in db.complete_titles(conn, text, limit)]
    finally:
        conn.close()

    return JSONResponse([{"value": value, "recipes": n} for value, n in rows])


# --- favourites -------------------------------------------------------------

@app.get("/api/favourites")
def api_favourites() -> JSONResponse:
    """How many favourites there are, and how many can no longer be found."""
    conn = get_conn()
    try:
        return JSONResponse(db.favourite_summary(conn))
    finally:
        conn.close()


@app.put("/api/favourites/{recipe_id}")
def api_add_favourite(recipe_id: int) -> JSONResponse:
    """Save a recipe. Idempotent: saving twice leaves one favourite."""
    conn = get_writable_conn()
    try:
        if not db.add_favourite(conn, recipe_id):
            raise HTTPException(status_code=404, detail="no such recipe")
        return JSONResponse({"id": recipe_id, "is_favourite": True,
                             **db.favourite_summary(conn)})
    finally:
        conn.close()


@app.delete("/api/favourites/{recipe_id}")
def api_remove_favourite(recipe_id: int) -> JSONResponse:
    """Remove a recipe from favourites. Removing one that is not saved is fine."""
    conn = get_writable_conn()
    try:
        if db.get_recipe_exists(conn, recipe_id) is False:
            raise HTTPException(status_code=404, detail="no such recipe")
        db.remove_favourite(conn, recipe_id)
        return JSONResponse({"id": recipe_id, "is_favourite": False,
                             **db.favourite_summary(conn)})
    finally:
        conn.close()


@app.get("/api/recipe/{recipe_id}/image")
def api_recipe_image(recipe_id: int,
                     size: Literal["full", "thumb"] = Q(default="full")) -> Response:
    """The recipe's photograph, read out of the book it came from.

    `size=thumb` is the small square-cropping version the results list shows.
    The `v` parameter the URLs carry is ignored here; it exists only so the
    browser's cache is keyed on the photo rather than on the recipe id.
    """
    conn = get_conn()
    try:
        row = conn.execute(
            """SELECT r.image_ref, b.path FROM recipes r
               JOIN books b ON b.id = r.book_id WHERE r.id = ?""",
            (recipe_id,),
        ).fetchone()
    finally:
        conn.close()

    if not row or not row["image_ref"]:
        raise HTTPException(status_code=404, detail="no photo for this recipe")

    loaded = load_image(row["path"], row["image_ref"],
                        cache_root=Path(db_path()).parent, thumb=(size == "thumb"))
    if loaded is None:
        raise HTTPException(
            status_code=404,
            detail="the photo could not be read; the book may have moved")

    data, content_type = loaded
    return Response(
        content=data,
        media_type=content_type,
        # The photo cannot change without the book changing, so cache hard.
        headers={"Cache-Control": "public, max-age=604800"},
    )


@app.get("/api/suggest")
def api_suggest(q: str = Q(default="", max_length=60)) -> JSONResponse:
    """Autocomplete over ingredients present in the library."""
    if not q.strip():
        return JSONResponse([])
    conn = get_conn()
    try:
        return JSONResponse(suggest_ingredients(conn, q, limit=10))
    finally:
        conn.close()


@app.get("/api/stats")
def api_stats() -> JSONResponse:
    """Headline numbers about the indexed library."""
    conn = get_conn()
    try:
        data: dict[str, Any] = dict(db.stats(conn))
        # Facets for the filter controls: only offer what the library holds.
        data["meals"] = [
            {"name": v, "recipes": n} for v, n in db.tag_counts(conn, "meal")
        ]
        data["cuisines"] = [
            {"name": v, "recipes": n} for v, n in db.tag_counts(conn, "cuisine")
        ]
        data["authors"] = [
            {"name": name, "recipes": n} for name, n in db.list_authors(conn)
        ]
        # Not "books": that key already holds the indexed book count.
        data["book_titles"] = [
            {"name": name, "recipes": n} for name, n in db.list_book_titles(conn)
        ]
        data["diets"] = [
            {"name": v, "recipes": n} for v, n in db.tag_counts(conn, "diet")
        ]
        data["allergens"] = [
            {"name": v, "recipes": n} for v, n in db.tag_counts(conn, "allergen")
        ]
        data["popular"] = [
            {"name": r["canonical"], "recipes": int(r["n_recipes"])}
            for r in conn.execute(
                "SELECT canonical, n_recipes FROM ingredients"
                " WHERE is_staple = 0 AND n_recipes > 0"
                " ORDER BY n_recipes DESC LIMIT 24"
            )
        ]
        return JSONResponse(data)
    finally:
        conn.close()


# --- library: folders, indexing runs and failures -------------------------

class SourceRequest(BaseModel):
    path: str


class IndexRequest(BaseModel):
    paths: list[str] = Field(default_factory=list)   # empty means all sources
    force: bool = False
    min_confidence: float = 0.4
    workers: int | None = None


class RetryRequest(BaseModel):
    path: str


def _book_json(row, diagnosis) -> dict:
    return {
        "path": row["path"],
        "name": Path(row["path"]).name,
        "title": row["title"],
        "format": row["format"],
        "size_mb": round((row["size_bytes"] or 0) / 1e6, 1),
        "n_recipes": row["n_recipes"],
        "error": row["error"],
        "cause": diagnosis.cause,
        "fix": diagnosis.fix,
        "retry_may_help": diagnosis.fixable_here,
    }


@app.get("/api/library")
def api_library() -> JSONResponse:
    """Folders, totals, and everything that needs attention."""
    conn = get_writable_conn()
    try:
        sources = []
        for row in db.list_sources(conn):
            info = inspect_folder(row["path"])
            sources.append({
                "id": row["id"],
                "path": row["path"],
                "added_at": row["added_at"],
                "last_indexed": row["last_indexed"],
                "exists": info.get("ok", False),
                "books_on_disk": info.get("books", 0),
                "by_format": info.get("by_format", {}),
                "error": None if info.get("ok") else info.get("error"),
            })

        return JSONResponse({
            "database": str(db_path()),
            "stats": db.stats(conn),
            "sources": sources,
            "failures": [
                _book_json(row, diagnose(row["error"])) for row in db.failed_books(conn)
            ],
            "empty": [
                _book_json(row, diagnose_empty(row["format"]))
                for row in db.empty_books(conn)
            ],
            "job": manager.snapshot(),
            "watch": watcher.status(),
        })
    finally:
        conn.close()


# --- books whose files are gone ------------------------------------------------

@app.get("/api/library/missing")
def api_missing_books() -> JSONResponse:
    """Indexed books no longer on disk, and folders too absent to judge."""
    conn = get_conn()
    try:
        return JSONResponse(prune.survey(conn).as_dict())
    finally:
        conn.close()


class RemoveMissingRequest(BaseModel):
    book_ids: list[int] = Field(min_length=1, max_length=100000)


@app.post("/api/library/missing/remove")
def api_remove_missing(request: RemoveMissingRequest) -> JSONResponse:
    """Remove books whose files are gone. Only books still missing are touched."""
    if manager.running:
        raise HTTPException(status_code=409,
                            detail="the library is being indexed — remove once that has finished")
    if mealie.manager.running():
        raise HTTPException(
            status_code=409,
            detail="recipes are being sent to Mealie — remove once that has finished")
    conn = get_writable_conn()
    try:
        books, recipes = prune.remove(conn, request.book_ids)
        # What is still missing after the removal, so the page can redraw at once.
        return JSONResponse({"removed": {"books": books, "recipes": recipes},
                             **prune.survey(conn).as_dict()})
    finally:
        conn.close()


class WatchRequest(BaseModel):
    enabled: bool


@app.get("/api/library/watch")
def api_watch_status() -> JSONResponse:
    """Automatic indexing: on or off, when it last looked, what it found."""
    return JSONResponse({"watch": watcher.status(), "job": manager.snapshot()})


@app.post("/api/library/watch")
def api_set_watch(request: WatchRequest) -> JSONResponse:
    """Switch automatic indexing on or off. Remembered in the index."""
    if request.enabled and not watcher.minutes:
        raise HTTPException(
            status_code=409,
            detail=f"automatic indexing is switched off on the server ({ENV_AUTO_INDEX}=off)")
    watcher.set_enabled(request.enabled)
    return JSONResponse(watcher.status())


@app.post("/api/library/watch/check")
def api_check_now() -> JSONResponse:
    """Look for new books now rather than at the next scheduled look."""
    started = watcher.check_once()
    return JSONResponse({"started": len(started), "watch": watcher.status(),
                         "job": manager.snapshot()})


def _picker_roots() -> list[Path]:
    """Where the folder picker may look: home, plus folders already added."""
    conn = get_writable_conn()
    try:
        registered = [row["path"] for row in db.list_sources(conn)]
    finally:
        conn.close()
    return browse_roots(registered)


@app.post("/api/library/inspect")
def api_inspect(request: SourceRequest) -> JSONResponse:
    """Check a folder before adding it, and report what is inside."""
    return JSONResponse(inspect_folder(request.path, roots=_picker_roots()))


@app.get("/api/library/browse")
def api_browse(path: str = Q(default="")) -> JSONResponse:
    """List sub-folders, so a path can be picked rather than typed."""
    return JSONResponse(list_directories(path or None, roots=_picker_roots()))


@app.post("/api/library/sources")
def api_add_source(request: SourceRequest) -> JSONResponse:
    """Add a folder to the library."""
    # Checked again here rather than trusting the browse step: adding a source
    # is what widens the picker, so it must not be the way around the limit.
    info = inspect_folder(request.path, roots=_picker_roots())
    if not info.get("ok"):
        raise HTTPException(status_code=400, detail=info.get("error", "invalid path"))

    conn = get_writable_conn()
    try:
        source_id = db.add_source(conn, info["path"])
        return JSONResponse({"id": source_id, **info})
    finally:
        conn.close()


@app.delete("/api/library/sources/{source_id}")
def api_remove_source(source_id: int) -> JSONResponse:
    """Stop watching a folder. Already-indexed recipes are left alone."""
    conn = get_writable_conn()
    try:
        if not db.remove_source(conn, source_id):
            raise HTTPException(status_code=404, detail="no such folder")
        return JSONResponse({"removed": source_id})
    finally:
        conn.close()


@app.post("/api/library/index")
def api_start_index(request: IndexRequest) -> JSONResponse:
    """Start an indexing run over the chosen folders, or all of them."""
    conn = get_writable_conn()
    try:
        paths = request.paths or [row["path"] for row in db.list_sources(conn)]
    finally:
        conn.close()

    if not paths:
        raise HTTPException(status_code=400, detail="add a folder first")

    try:
        return JSONResponse(manager.start(
            paths, db_path(),
            force=request.force,
            min_confidence=request.min_confidence,
            workers=request.workers,
        ))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/library/retry")
def api_retry(request: RetryRequest) -> JSONResponse:
    """Re-index one book that previously failed."""
    if not Path(request.path).exists():
        raise HTTPException(status_code=404, detail="that file is no longer there")
    try:
        return JSONResponse(manager.start([request.path], db_path(), force=True))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/api/library/job")
def api_job() -> JSONResponse:
    """Live progress of the current or most recent indexing run."""
    return JSONResponse(manager.snapshot())


@app.post("/api/library/job/cancel")
def api_cancel() -> JSONResponse:
    """Stop the running job after the book in flight."""
    return JSONResponse({"cancelled": manager.cancel(), **manager.snapshot()})


# --- Mealie --------------------------------------------------------------------

def _mealie_state(conn: sqlite3.Connection, recipe_id: int) -> dict | None:
    """Whether the recipe page offers Mealie, and where the recipe is there."""
    settings = mealie.settings_from_env()
    if settings is None:
        return None
    sent = mealie.sent_to(conn, recipe_id)
    current = sent if sent and sent.server == settings.url else None
    return {"url": current.url if current else None}


def _mealie_settings() -> mealie.Settings:
    settings = mealie.settings_from_env()
    if settings is None:
        raise HTTPException(
            status_code=409,
            detail=f"no Mealie server is set up — set {mealie.ENV_URL} and {mealie.ENV_TOKEN} "
                   "where Pantry Chef runs, then restart it")
    return settings


@app.get("/api/mealie")
def api_mealie(check: bool = Q(default=False)) -> JSONResponse:
    """Whether a Mealie server is set up, the export job, and with `check`, a live test."""
    settings = mealie.settings_from_env()
    data: dict[str, Any] = {
        "configured": settings is not None,
        "server": settings.url if settings else None,
        "job": mealie.manager.snapshot(),
    }
    if settings and check:
        try:
            mealie.MealieClient(settings, timeout=10).group_slug()
            data["reachable"], data["error"] = True, None
        except mealie.MealieError as err:
            data["reachable"], data["error"] = False, str(err)
    return JSONResponse(data)


@app.get("/api/mealie/books")
def api_mealie_books() -> JSONResponse:
    """Every indexed book with how many of its recipes are in Mealie already."""
    settings = mealie.settings_from_env()
    conn = get_conn()
    try:
        sent_ids = {rid for rid, sent in mealie.exported(conn).items()
                    if settings and sent.server == settings.url}
        per_book: dict[int, int] = {}
        for row in conn.execute("SELECT id, book_id FROM recipes"):
            if row["id"] in sent_ids:
                per_book[row["book_id"]] = per_book.get(row["book_id"], 0) + 1
        books = [{
            "id": row["id"],
            "title": row["title"] or Path(row["path"]).stem,
            "author": row["author"],
            "n_recipes": row["n_recipes"],
            "n_sent": per_book.get(row["id"], 0),
        } for row in conn.execute(
            "SELECT id, title, author, path, n_recipes FROM books "
            "WHERE status = 'indexed' AND n_recipes > 0 "
            "ORDER BY title COLLATE NOCASE, path")]
        return JSONResponse({"books": books})
    finally:
        conn.close()


@app.post("/api/mealie/recipes/{recipe_id}")
def api_mealie_send_recipe(recipe_id: int) -> JSONResponse:
    """Send one recipe now. Answers with where it is in Mealie."""
    settings = _mealie_settings()
    conn = get_writable_conn()
    try:
        if not db.get_recipe_exists(conn, recipe_id):
            raise HTTPException(status_code=404, detail="no such recipe")
        outcome = mealie.send_recipe(conn, mealie.MealieClient(settings), recipe_id,
                                     cache_root=Path(db_path()).parent)
    finally:
        conn.close()
    if outcome.status == "failed":
        raise HTTPException(status_code=502, detail=outcome.message)
    return JSONResponse({"status": outcome.status, "url": outcome.url,
                         "message": outcome.message})


class MealieExportRequest(BaseModel):
    """Which books to send; none listed means the whole library."""

    book_ids: list[int] | None = Field(default=None, max_length=10000)


@app.post("/api/mealie/export")
def api_mealie_export(request: MealieExportRequest) -> JSONResponse:
    """Start sending recipes in the background; poll GET /api/mealie for progress."""
    settings = _mealie_settings()
    if manager.running:
        # A re-read gives every recipe a new id under the export's feet.
        raise HTTPException(status_code=409,
                            detail="the library is being indexed — send once that has finished")
    conn = get_conn()
    try:
        ids = mealie.recipe_ids(conn, book_ids=request.book_ids)
        if request.book_ids is None:
            label = "the whole library"
        elif len(request.book_ids) == 1:
            row = conn.execute("SELECT title, path FROM books WHERE id = ?",
                               (request.book_ids[0],)).fetchone()
            label = (row["title"] or Path(row["path"]).stem) if row else "one book"
        else:
            label = f"{len(request.book_ids)} books"
    finally:
        conn.close()
    if not ids:
        raise HTTPException(status_code=400, detail="no recipes to send")
    try:
        return JSONResponse(mealie.manager.start(settings, db_path(), ids, label))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/mealie/export/cancel")
def api_mealie_cancel() -> JSONResponse:
    """Stop the export after the recipe in flight."""
    return JSONResponse({"cancelled": mealie.manager.cancel(),
                         "job": mealie.manager.snapshot()})


@app.get("/recipe/{recipe_id}")
def recipe_page(recipe_id: int) -> FileResponse:
    """Serve the standalone recipe card; it fetches its own data."""
    return _page("recipe.html")


@app.get("/library")
def library_page() -> FileResponse:
    """Serve the library management page."""
    return _page("library.html")


@app.get("/shopping")
def shopping_page() -> FileResponse:
    """Serve the shopping list."""
    return _page("shopping.html")


# --- the shopping list ------------------------------------------------------------

class ShoppingAdd(BaseModel):
    scale: float = Field(default=1.0, gt=0, le=shopping.MAX_SCALE)


class TickRequest(BaseModel):
    ticked: bool


class ExtraRequest(BaseModel):
    text: str = Field(max_length=shopping.MAX_EXTRA_LENGTH)


class ExtraDoneRequest(BaseModel):
    done: bool


def _shopping_read() -> sqlite3.Connection:
    # The list is readable before any library exists: it is simply empty.
    return get_writable_conn()


@app.get("/api/shopping")
def api_shopping() -> JSONResponse:
    """The list: its recipes, their ingredients added up by aisle, and extras."""
    conn = _shopping_read()
    try:
        return JSONResponse(shopping.build(conn))
    finally:
        conn.close()


@app.get("/api/shopping/summary")
def api_shopping_summary() -> JSONResponse:
    """How many recipes are on the list, for the badge in the navigation."""
    conn = _shopping_read()
    try:
        return JSONResponse(shopping.summary(conn))
    finally:
        conn.close()


@app.put("/api/shopping/recipes/{recipe_id}")
def api_shopping_add(recipe_id: int, request: ShoppingAdd) -> JSONResponse:
    """Put a recipe on the list at a number of servings, or change them."""
    conn = get_writable_conn()
    try:
        if not shopping.add(conn, recipe_id, request.scale):
            raise HTTPException(status_code=404, detail="no such recipe")
        return JSONResponse({"id": recipe_id, "scale": request.scale, **shopping.summary(conn)})
    finally:
        conn.close()


@app.delete("/api/shopping/recipes/{recipe_id}")
def api_shopping_remove(recipe_id: int) -> JSONResponse:
    conn = get_writable_conn()
    try:
        if not shopping.remove(conn, recipe_id):
            raise HTTPException(status_code=404, detail="no such recipe")
        return JSONResponse({"id": recipe_id, "scale": None, **shopping.summary(conn)})
    finally:
        conn.close()


@app.put("/api/shopping/ticks/{item_key}")
def api_shopping_tick(request: TickRequest,
                      item_key: str = PathParam(max_length=200)) -> JSONResponse:
    """Tick an ingredient off, or back on."""
    conn = get_writable_conn()
    try:
        shopping.tick(conn, item_key, request.ticked)
        return JSONResponse({"key": item_key, "ticked": request.ticked})
    finally:
        conn.close()


@app.post("/api/shopping/extras")
def api_shopping_add_extra(request: ExtraRequest) -> JSONResponse:
    """Add something to buy that no recipe asked for."""
    conn = get_writable_conn()
    try:
        extra_id = shopping.add_extra(conn, request.text)
    except ValueError as err:
        raise HTTPException(status_code=422, detail=str(err)) from None
    finally:
        conn.close()
    return JSONResponse({"id": extra_id})


@app.patch("/api/shopping/extras/{extra_id}")
def api_shopping_extra_done(extra_id: int, request: ExtraDoneRequest) -> JSONResponse:
    conn = get_writable_conn()
    try:
        if not shopping.set_extra_done(conn, extra_id, request.done):
            raise HTTPException(status_code=404, detail="no such item")
        return JSONResponse({"id": extra_id, "done": request.done})
    finally:
        conn.close()


@app.delete("/api/shopping/extras/{extra_id}")
def api_shopping_remove_extra(extra_id: int) -> JSONResponse:
    conn = get_writable_conn()
    try:
        if not shopping.remove_extra(conn, extra_id):
            raise HTTPException(status_code=404, detail="no such item")
        return JSONResponse({"id": extra_id})
    finally:
        conn.close()


@app.delete("/api/shopping")
def api_shopping_clear() -> JSONResponse:
    """Start a new list."""
    conn = get_writable_conn()
    try:
        shopping.clear(conn)
        return JSONResponse(shopping.summary(conn))
    finally:
        conn.close()


@app.get("/")
def index() -> FileResponse:
    """Serve the single-page UI."""
    return _page("index.html")


class FreshStaticFiles(StaticFiles):
    """Static files that are always revalidated.

    The default caching left the browser serving a stale stylesheet after an
    edit, which is confusing and, on a local app, buys nothing: these files come
    off the same disk the browser is running on. `no-cache` still allows a 304,
    so an unchanged file costs a request header and no body.
    """

    def file_response(self, *args, **kwargs) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


if STATIC_DIR.exists():
    app.mount("/static", FreshStaticFiles(directory=STATIC_DIR), name="static")
