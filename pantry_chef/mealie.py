"""Send recipes to a Mealie server (https://mealie.io).

Pantry Chef finds recipes; Mealie is where a household plans meals and keeps
a shopping list. This module copies recipes across, one at a time or a whole
library in the background, as the library page's export job.

What is sent is the recipe as Pantry Chef shows it: corrections included,
ingredients in metric, the method split into steps, the book's photo, and the
meal type, cuisine and diets as Mealie categories and tags. A time the book
did not state is left out rather than passed off as the book's.

Mealie is the source of truth for what it holds. A recipe sent earlier is
remembered (keyed like favourites, so a re-index does not forget it), but the
memory is checked against Mealie before it is trusted: one deleted there is
sent again, and one that already exists there under the same name is linked
rather than duplicated.

Only the standard library is used, so the export adds no dependency.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import db
from .images import load_image
from .models import display_title, split_steps
from .parse.metric import convert_text, to_metric_line
from .search import SearchResult, get_recipe

ENV_URL = "MEALIE_URL"
ENV_TOKEN = "MEALIE_TOKEN"

# Time sources that mean the book (or the user) stated the time; anything else
# is Pantry Chef's estimate and is not sent as if it were the book's.
STATED_TIME_SOURCES = ("label", "labels-summed", "edited")

TAGGED_DIETS = ("vegetarian", "vegan")

TIMEOUT = 30 # seconds per request; creating a recipe parses it server-side
_IMAGE_EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png",
                     "image/webp": "webp", "image/gif": "gif"}


class MealieError(Exception):
    """Mealie could not be reached, or refused a request. The message says why."""


@dataclass(slots=True)
class Settings:
    url: str
    token: str


def settings_from_env() -> Settings | None:
    """The Mealie server to use, or None when none is configured."""
    url = os.environ.get(ENV_URL, "").strip().rstrip("/")
    token = os.environ.get(ENV_TOKEN, "").strip()
    if not url or not token:
        return None
    return Settings(url, token)


# --- the recipe as Mealie reads it ------------------------------------------------

def _iso_minutes(minutes: int | None) -> str | None:
    if not minutes or minutes <= 0:
        return None
    hours, rest = divmod(int(minutes), 60)
    return "PT" + (f"{hours}H" if hours else "") + (f"{rest}M" if rest else "")


def _title_case(value: str) -> str:
    return value[:1].upper() + value[1:] if value else value


def to_schema_org(recipe: SearchResult, *, author: str = "", metric: bool = True) -> dict:
    """A schema.org Recipe, the format Mealie imports from any website.

    Mealie turns `recipeCategory` into categories and `keywords` into tags when
    asked to, so meal types become categories and the book, cuisine and diets
    become tags: the book tag is what lets Mealie filter by cookbook.
    """
    book = recipe.book_title or Path(recipe.book_path).stem
    source = f"From {book}" + (f" by {author}" if author else "")
    if recipe.page:
        source += f", page {recipe.page}"

    ingredients = []
    for item in recipe.ingredients:
        line = item.raw or item.display
        ingredients.append(to_metric_line(line) if metric else line)

    steps = split_steps(recipe.instructions)
    if metric:
        steps = [convert_text(step) for step in steps]

    # Only the diets the recipe page itself shows as tags: "no red meat" and
    # "pescatarian" are true of most desserts and would bury Mealie's tag list.
    diets = [d for d in recipe.diets if d in TAGGED_DIETS]
    keywords = [book, *([recipe.cuisine] if recipe.cuisine else []), *diets]
    data: dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "Recipe",
        "name": display_title(recipe.title),
        "description": source + ".",
        "recipeIngredient": [line for line in ingredients if line.strip()],
        "recipeInstructions": [{"@type": "HowToStep", "text": s} for s in steps],
        "recipeCategory": [_title_case(m) for m in recipe.meals],
        "keywords": ", ".join(dict.fromkeys(k for k in keywords if k)),
    }
    if recipe.servings:
        data["recipeYield"] = recipe.servings
    if recipe.cuisine:
        data["recipeCuisine"] = _title_case(recipe.cuisine)
    if author:
        data["author"] = {"@type": "Person", "name": author}
    if recipe.time_source in STATED_TIME_SOURCES:
        total = _iso_minutes(recipe.total_minutes)
        if total:
            data["totalTime"] = total
        active = _iso_minutes(recipe.active_minutes)
        if active and recipe.active_minutes != recipe.total_minutes:
            data["prepTime"] = active
    return data


# --- talking to Mealie ------------------------------------------------------------

class MealieClient:
    """The few calls the export needs, over plain urllib."""

    def __init__(self, settings: Settings, *, timeout: float = TIMEOUT) -> None:
        self.url = settings.url
        self.token = settings.token
        self.timeout = timeout
        self._group: str | None = None

    def _request(self, method: str, path: str, *, body: bytes | None = None,
                 content_type: str | None = None, ok_404: bool = False) -> Any:
        request = urllib.request.Request(self.url + path, data=body, method=method)
        request.add_header("Authorization", f"Bearer {self.token}")
        request.add_header("Accept", "application/json")
        if content_type:
            request.add_header("Content-Type", content_type)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as err:
            if ok_404 and err.code == 404:
                return None
            raise MealieError(_explain_http(err)) from err
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            reason = getattr(err, "reason", err)
            raise MealieError(f"cannot reach Mealie at {self.url}: {reason}") from err
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except ValueError as err:
            raise MealieError(f"Mealie at {self.url} sent something that is not JSON — "
                              "is MEALIE_URL the address of Mealie itself?") from err

    def _json(self, method: str, path: str, payload: Any) -> Any:
        return self._request(method, path, body=json.dumps(payload).encode(),
                             content_type="application/json")

    def group_slug(self) -> str:
        """The user's group, which recipe links need. Also proves the token works."""
        if self._group is None:
            me = self._request("GET", "/api/users/self")
            self._group = str(me.get("groupSlug") or "home")
        return self._group

    def recipe_url(self, slug: str) -> str:
        return f"{self.url}/g/{urllib.parse.quote(self.group_slug())}/r/{urllib.parse.quote(slug)}"

    def recipe_exists(self, slug: str) -> bool:
        found = self._request("GET", f"/api/recipes/{urllib.parse.quote(slug)}", ok_404=True)
        return found is not None

    def find_by_name(self, name: str) -> str | None:
        """The slug of a recipe with exactly this name, ignoring case."""
        query = urllib.parse.urlencode({"search": name, "perPage": 50, "page": 1})
        found = self._request("GET", f"/api/recipes?{query}")
        wanted = name.strip().casefold()
        for item in found.get("items", []):
            if str(item.get("name", "")).strip().casefold() == wanted:
                return str(item["slug"])
        return None

    def create(self, recipe: dict) -> str:
        """Create a recipe from schema.org JSON; returns its slug."""
        slug = self._json("POST", "/api/recipes/create/html-or-json", {
            "data": json.dumps(recipe, ensure_ascii=False),
            "includeTags": True,
            "includeCategories": True,
        })
        if not isinstance(slug, str) or not slug:
            raise MealieError("Mealie did not say where it saved the recipe")
        return slug

    def upload_image(self, slug: str, data: bytes, content_type: str) -> None:
        extension = _IMAGE_EXTENSIONS.get(content_type, "jpg")
        boundary = uuid.uuid4().hex
        body = b"".join([
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="image"; filename="photo.{extension}"\r\n'
            .encode(),
            f"Content-Type: {content_type}\r\n\r\n".encode(),
            data,
            f"\r\n--{boundary}\r\n".encode(),
            b'Content-Disposition: form-data; name="extension"\r\n\r\n',
            extension.encode(),
            f"\r\n--{boundary}--\r\n".encode(),
        ])
        self._request("PUT", f"/api/recipes/{urllib.parse.quote(slug)}/image", body=body,
                      content_type=f"multipart/form-data; boundary={boundary}")


def _explain_http(err: urllib.error.HTTPError) -> str:
    try:
        detail = json.loads(err.read() or b"{}").get("detail", "")
        if isinstance(detail, dict):
            detail = detail.get("message", "")
    except (ValueError, AttributeError):
        detail = ""
    if err.code == 401:
        return "Mealie refused the API token (401) — create a new one under Profile → API Tokens"
    if err.code == 403:
        return "this Mealie user may not create recipes (403)"
    return f"Mealie answered {err.code}" + (f": {detail}" if detail else "")


# --- remembering what was sent ----------------------------------------------------

@dataclass(slots=True)
class Sent:
    slug: str
    server: str
    url: str


def exported(conn: sqlite3.Connection) -> dict[int, Sent]:
    """Current recipe id → where it went, for every recipe sent to Mealie."""
    if not db.has_table(conn, "mealie_exports"):
        return {}
    sql = db.keyed_ids_sql(conn, "mealie_exports", "ranked.id, k.slug, k.server, k.url")
    return {int(row[0]): Sent(row[1], row[2], row[3]) for row in conn.execute(sql)}


def sent_to(conn: sqlite3.Connection, recipe_id: int) -> Sent | None:
    """Where one recipe went, if it was sent."""
    key = db.recipe_key(conn, recipe_id) if db.has_table(conn, "mealie_exports") else None
    if key is None:
        return None
    path, title_key, occurrence, _title = key
    row = conn.execute(
        """SELECT slug, server, url FROM mealie_exports
           WHERE book_path = ? AND title_key = ? AND occurrence = ?""",
        (path, title_key, occurrence)).fetchone()
    return Sent(row[0], row[1], row[2]) if row else None


def _remember(conn: sqlite3.Connection, recipe_id: int, slug: str, server: str,
              url: str) -> None:
    key = db.recipe_key(conn, recipe_id)
    if key is None:
        return
    path, title_key, occurrence, title = key
    conn.execute(
        """INSERT INTO mealie_exports (book_path, title_key, occurrence, title, slug,
                                         server, url)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(book_path, title_key, occurrence) DO UPDATE SET
               slug = excluded.slug, server = excluded.server, url = excluded.url,
               title = excluded.title, sent_at = datetime('now')""",
        (path, title_key, occurrence, title, slug, server, url),
    )
    conn.commit()


# --- sending ----------------------------------------------------------------------

@dataclass(slots=True)
class Outcome:
    """What happened to one recipe."""

    recipe_id: int
    title: str
    status: str            # sent | already | linked | failed
    slug: str = ""
    url: str = ""
    message: str = ""


def send_recipe(conn: sqlite3.Connection, client: MealieClient, recipe_id: int, *,
                cache_root: Path | None = None, metric: bool = True) -> Outcome:
    """Put one recipe in Mealie, unless it is already there.

    `conn` must be writable: what was sent is recorded in it.
    """
    recipe = get_recipe(conn, recipe_id)
    if recipe is None:
        return Outcome(recipe_id, "", "failed", message="no such recipe")
    title = display_title(recipe.title)

    try:
        previous = sent_to(conn, recipe_id)
        if previous and previous.server == client.url and client.recipe_exists(previous.slug):
            return Outcome(recipe_id, title, "already", previous.slug,
                           client.recipe_url(previous.slug))

        same_name = client.find_by_name(title)
        if same_name:
            url = client.recipe_url(same_name)
            _remember(conn, recipe_id, same_name, client.url, url)
            return Outcome(recipe_id, title, "linked", same_name, url,
                           "a recipe with this name was already in Mealie")

        author_row = conn.execute("SELECT author FROM books WHERE path = ?",
                                  (recipe.book_path,)).fetchone()
        author = author_row[0] if author_row else ""
        slug = client.create(to_schema_org(recipe, author=author, metric=metric))
        url = client.recipe_url(slug)
        _remember(conn, recipe_id, slug, client.url, url)

        message = ""
        if recipe.image_ref:
            photo = load_image(recipe.book_path, recipe.image_ref, cache_root=cache_root)
            if photo is None:
                message = "the photo could not be read from the book"
            else:
                try:
                    client.upload_image(slug, photo[0], photo[1])
                except MealieError as err:
                    message = f"sent without its photo: {err}"
        return Outcome(recipe_id, title, "sent", slug, url, message)
    except MealieError as err:
        return Outcome(recipe_id, title, "failed", message=str(err))


def recipe_ids(conn: sqlite3.Connection, *, book_ids: Iterable[int] | None = None,
               min_confidence: float = 0.0) -> list[int]:
    """Recipes to send, in reading order: from some books, or the whole library."""
    sql = ("SELECT r.id FROM recipes r JOIN books b ON b.id = r.book_id "
           "WHERE r.confidence >= ?")
    params: list[Any] = [min_confidence]
    if book_ids is not None:
        ids = [int(i) for i in book_ids]
        if not ids:
            return []
        sql += f" AND r.book_id IN ({','.join('?' * len(ids))})"
        params.extend(ids)
    sql += " ORDER BY b.title, b.id, r.order_in_book, r.id"
    return [int(row[0]) for row in conn.execute(sql, params)]


def send_many(conn: sqlite3.Connection, client: MealieClient, ids: list[int], *,
              cache_root: Path | None = None,
              on_outcome: Callable[[Outcome], None] | None = None,
              cancelled: Callable[[], bool] = lambda: False) -> dict[str, int]:
    """Send recipes one after another; returns how many ended each way.

    A failure does not stop the run, except when Mealie itself is unreachable
    or refuses the token — then every further recipe would fail the same way.
    """
    counts = {"sent": 0, "already": 0, "linked": 0, "failed": 0}
    client.group_slug()   # fails fast on a wrong address or token
    for recipe_id in ids:
        if cancelled():
            break
        outcome = send_recipe(conn, client, recipe_id, cache_root=cache_root)
        counts[outcome.status] += 1
        if on_outcome:
            on_outcome(outcome)
        if outcome.status == "failed" and _is_fatal(outcome.message):
            raise MealieError(outcome.message)
    return counts


def _is_fatal(message: str) -> bool:
    return message.startswith("cannot reach Mealie") or "(401)" in message


# --- the export job the library page runs -----------------------------------------

@dataclass
class ExportJob:
    id: str
    label: str
    total: int
    state: str = "running"            # running | done | cancelled | failed
    done: int = 0
    counts: dict[str, int] = field(default_factory=lambda: {
        "sent": 0, "already": 0, "linked": 0, "failed": 0})
    current: str = ""
    error: str = ""
    problems: list[dict[str, Any]] = field(default_factory=list)
    started: float = field(default_factory=time.time)
    finished: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "label": self.label, "state": self.state,
            "total": self.total, "done": self.done, "counts": dict(self.counts),
            "current": self.current, "error": self.error,
            "problems": list(self.problems[-50:]),
            "elapsed": round((self.finished or time.time()) - self.started, 1),
        }


class ExportManager:
    """One export at a time, on a daemon thread, polled through `snapshot()`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._job: ExportJob | None = None
        self._thread: threading.Thread | None = None
        self._cancel = threading.Event()

    def running(self) -> bool:
        with self._lock:
            return bool(self._thread and self._thread.is_alive())

    def snapshot(self) -> dict[str, Any] | None:
        with self._lock:
            return self._job.as_dict() if self._job else None

    def start(self, settings: Settings, db_file: str | Path, ids: list[int],
              label: str) -> dict[str, Any]:
        if self.running():
            raise RuntimeError("an export is already running")
        job = ExportJob(uuid.uuid4().hex[:8], label, len(ids))
        self._cancel.clear()
        thread = threading.Thread(target=self._run, args=(job, settings, Path(db_file), ids),
                                  name="mealie-export", daemon=True)
        with self._lock:
            self._job, self._thread = job, thread
        thread.start()
        return job.as_dict()

    def cancel(self) -> bool:
        if not self.running():
            return False
        self._cancel.set()
        return True

    def wait(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread:
            thread.join(timeout)

    def _run(self, job: ExportJob, settings: Settings, db_file: Path, ids: list[int]) -> None:
        conn = db.connect(db_file)
        try:
            def record(outcome: Outcome) -> None:
                with self._lock:
                    job.done += 1
                    job.counts[outcome.status] += 1
                    job.current = outcome.title
                    # Linking to a same-named recipe is the export working as
                    # meant; only a failure or a missing photo needs a look.
                    if outcome.status == "failed" or (outcome.status == "sent"
                                                      and outcome.message):
                        job.problems.append({"id": outcome.recipe_id, "title": outcome.title,
                                             "status": outcome.status,
                                             "message": outcome.message})

            send_many(conn, MealieClient(settings), ids, cache_root=db_file.parent,
                      on_outcome=record, cancelled=self._cancel.is_set)
            final = "cancelled" if self._cancel.is_set() else "done"
            with self._lock:
                job.state = final
        except MealieError as err:
            with self._lock:
                job.state, job.error = "failed", str(err)
        except Exception as err:  # noqa: BLE001 — reported on the page, not lost with the thread
            with self._lock:
                job.state, job.error = "failed", f"{type(err).__name__}: {err}"
        finally:
            with self._lock:
                job.current = ""
                job.finished = time.time()
            conn.close()


manager = ExportManager()
