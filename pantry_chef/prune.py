"""Remove books whose files are gone, when the user asks.

Indexing only ever adds: a book that disappears from disk keeps its recipes,
because the commonest reason a file is missing is a folder that is not there
right now — an unplugged drive, an unmounted share — and the books in it should
not vanish with it. That leaves books that really were deleted or moved in the
library, in search results and in the book menus. This module finds them and,
only when asked, removes them.

The safety rule: a book counts as missing only when the folder it lives in is
reachable and not empty. A share that is not mounted looks exactly like an
empty folder (Docker even creates one in its place), so books under an empty
or absent folder are reported as unreachable and left alone.

What the user made is kept. Favourites, corrections, the shopping list and the
Mealie record are keyed on the book's path and title, not on its recipes, so
they stay in the database as unresolved rows and come back if the book does.
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from . import db


@dataclass(slots=True)
class MissingBook:
    id: int
    path: str
    title: str
    author: str
    n_recipes: int


@dataclass(slots=True)
class Survey:
    """Books whose files are gone, and folders that could not be checked."""

    missing: list[MissingBook] = field(default_factory=list)
    # folder -> how many indexed books under it were left alone because the
    # folder is absent or empty
    unreachable: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "missing": [{"id": b.id, "path": b.path, "title": b.title, "author": b.author,
                         "n_recipes": b.n_recipes} for b in self.missing],
            "recipes": sum(b.n_recipes for b in self.missing),
            "unreachable": [{"path": p, "books": n} for p, n in sorted(self.unreachable.items())],
        }


def _root_for(path: str, sources: list[str]) -> str:
    """The folder whose reachability decides about this book.

    The watched folder that holds it, the deepest one if they nest. A book
    indexed from the command line without a watched folder is judged by the
    folder it was in: anything higher up is no evidence, since /Volumes or
    /mnt is never empty while the one drive that matters is unplugged.
    """
    candidates = [s for s in sources if path == s or path.startswith(s.rstrip("/") + "/")]
    if candidates:
        return max(candidates, key=len)
    return str(PurePosixPath(path).parent)


def _reachable(folder: str) -> bool:
    """Present and not empty: an unmounted share is an empty directory."""
    try:
        with os.scandir(folder) as entries:
            return any(True for _ in entries)
    except OSError:
        return False


def survey(conn: sqlite3.Connection) -> Survey:
    """Every indexed book whose file is gone from a folder that is there."""
    sources = [row["path"] for row in db.list_sources(conn)]
    reachable: dict[str, bool] = {}
    result = Survey()
    rows = conn.execute(
        "SELECT id, path, title, author, n_recipes FROM books ORDER BY title COLLATE NOCASE, path")
    for row in rows:
        if os.path.exists(row["path"]):
            continue
        root = _root_for(row["path"], sources)
        if root not in reachable:
            reachable[root] = _reachable(root)
        if not reachable[root]:
            result.unreachable[root] = result.unreachable.get(root, 0) + 1
            continue
        result.missing.append(MissingBook(
            int(row["id"]), row["path"], row["title"] or Path(row["path"]).stem,
            row["author"], int(row["n_recipes"])))
    return result


def remove(conn: sqlite3.Connection, book_ids: list[int]) -> tuple[int, int]:
    """Remove these books and their recipes; returns (books, recipes) removed.

    Only books that `survey` still reports as missing are removed, so a stale
    page or a file that has come back cannot take a present book with it.
    """
    allowed = {b.id: b for b in survey(conn).missing}
    chosen = [allowed[i] for i in dict.fromkeys(book_ids) if i in allowed]
    recipes = 0
    for book in chosen:
        recipes += conn.execute(
            "SELECT COUNT(*) FROM recipes WHERE book_id = ?", (book.id,)).fetchone()[0]
        db.delete_book_recipes(conn, book.id)
        conn.execute("DELETE FROM books WHERE id = ?", (book.id,))
    if chosen:
        conn.commit()
        db.refresh_ingredient_counts(conn)   # suggestions should not offer what is gone
    return len(chosen), recipes
