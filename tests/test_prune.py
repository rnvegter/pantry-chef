"""Removing books whose files are gone.

Indexing only adds, so a deleted or moved book stays in the library until the
user removes it. These tests pin down the two things that matter: a book that
really is gone can be removed, cleanly, with what the user made kept; and a
folder that is only absent for now (an unmounted share, which looks like an
empty folder) never costs a single book.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).parent))

import make_fixtures

from pantry_chef import db, prune
from pantry_chef.cli import main
from pantry_chef.index import ingest
from pantry_chef.search import Query, search

FIXTURES = Path(__file__).parent / "fixtures"
WELL, LOOSE, PDF = "small-kitchen-well.epub", "small-kitchen-loose.epub", "small-kitchen.pdf"


@pytest.fixture(scope="module", autouse=True)
def fixtures():
    make_fixtures.build_all(FIXTURES)


@pytest.fixture
def library(tmp_path):
    """Three books in a watched folder, indexed."""
    books = tmp_path / "books"
    books.mkdir()
    for name in (WELL, LOOSE, PDF):
        shutil.copy(FIXTURES / name, books / name)
    database = tmp_path / "library.db"
    conn = db.connect(database)
    db.add_source(conn, str(books))
    conn.close()
    ingest([books], database, workers=1)
    return books, database


def _book_id(conn, name: str) -> int:
    return int(conn.execute("SELECT id FROM books WHERE path LIKE ?", (f"%{name}",)).fetchone()[0])


def _recipe_ids(conn, name: str) -> list[int]:
    return [int(r[0]) for r in conn.execute(
        "SELECT r.id FROM recipes r JOIN books b ON b.id = r.book_id WHERE b.path LIKE ?",
        (f"%{name}",))]


def test_nothing_is_missing_while_every_file_is_there(library):
    _books, database = library
    found = prune.survey(db.connect(database))
    assert found.missing == [] and found.unreachable == {}


def test_a_deleted_book_is_found_and_removed_cleanly(library):
    books, database = library
    conn = db.connect(database)
    doomed = _recipe_ids(conn, WELL)
    assert len(doomed) == 5, "precondition: the book has recipes to remove"
    (books / WELL).unlink()

    found = prune.survey(conn)
    assert [b.path for b in found.missing] == [str(books / WELL)]
    assert found.missing[0].n_recipes == 5 and found.unreachable == {}

    assert prune.remove(conn, [found.missing[0].id]) == (1, 5)
    assert conn.execute("SELECT COUNT(*) FROM books WHERE path LIKE ?",
                        (f"%{WELL}",)).fetchone()[0] == 0
    marks = ",".join("?" * len(doomed))
    for table, column in (("recipes", "id"), ("recipes_fts", "rowid"),
                          ("recipe_ingredients", "recipe_id"), ("recipe_tags", "recipe_id")):
        left = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {column} IN ({marks})",
                            doomed).fetchone()[0]
        assert left == 0, f"{table} still holds rows for removed recipes"
    # The other two books, and search, are untouched.
    assert len(_recipe_ids(conn, LOOSE)) == 5 and len(_recipe_ids(conn, PDF)) == 5
    results, _total = search(conn, Query(text="linguine"))
    assert results and all(WELL not in r.book_path for r in results)
    assert prune.survey(conn).missing == []


def test_ingredient_counts_follow_the_removal(library):
    books, database = library
    conn = db.connect(database)
    before = conn.execute("SELECT n_recipes FROM ingredients WHERE canonical = 'linguine'"
                          ).fetchone()[0]
    assert before == 3, "precondition: all three books have the linguine recipe"
    (books / WELL).unlink()
    prune.remove(conn, [b.id for b in prune.survey(conn).missing])
    after = conn.execute("SELECT n_recipes FROM ingredients WHERE canonical = 'linguine'"
                         ).fetchone()[0]
    assert after == 2


def test_an_empty_folder_is_never_pruned(library):
    """An unmounted share is an empty folder; its books must not be removed."""
    books, database = library
    conn = db.connect(database)
    for name in (WELL, LOOSE, PDF):
        (books / name).unlink()

    found = prune.survey(conn)
    assert found.missing == []
    assert found.unreachable == {str(books): 3}
    every_id = [int(r[0]) for r in conn.execute("SELECT id FROM books")]
    assert prune.remove(conn, every_id) == (0, 0)
    assert conn.execute("SELECT COUNT(*) FROM recipes").fetchone()[0] == 15


def test_an_absent_folder_is_never_pruned(library):
    books, database = library
    shutil.rmtree(books)
    found = prune.survey(db.connect(database))
    assert found.missing == [] and found.unreachable == {str(books): 3}


def test_only_books_that_are_still_missing_are_removed(library):
    """A stale page, or a file that came back, cannot take a present book along."""
    books, database = library
    conn = db.connect(database)
    present, gone = _book_id(conn, LOOSE), _book_id(conn, WELL)
    (books / WELL).unlink()
    assert prune.remove(conn, [present, gone, gone, 999999]) == (1, 5)
    assert len(_recipe_ids(conn, LOOSE)) == 5


def test_a_favourite_survives_and_returns_with_the_book(library, tmp_path):
    books, database = library
    conn = db.connect(database)
    recipe_id = _recipe_ids(conn, WELL)[0]
    assert db.add_favourite(conn, recipe_id)
    title = conn.execute("SELECT title FROM recipes WHERE id = ?", (recipe_id,)).fetchone()[0]
    (books / WELL).unlink()
    prune.remove(conn, [b.id for b in prune.survey(conn).missing])

    assert conn.execute("SELECT COUNT(*) FROM favourites").fetchone()[0] == 1, \
        "the favourite is kept, unresolved"
    assert db.favourite_ids(conn) == set()
    conn.close()

    shutil.copy(FIXTURES / WELL, books / WELL)
    ingest([books], database, workers=1)
    conn = db.connect(database)
    back = list(db.favourite_ids(conn))
    assert len(back) == 1
    assert conn.execute("SELECT title FROM recipes WHERE id = ?", (back[0],)).fetchone()[0] \
        == title


def test_a_book_outside_any_watched_folder_is_judged_by_its_own_folder(tmp_path):
    """Without a watched folder, nothing higher up is evidence: /Volumes is never
    empty while the one drive that matters is unplugged."""
    shelf = tmp_path / "drive" / "Cookbooks"
    shelf.mkdir(parents=True)
    for name in (WELL, LOOSE):
        shutil.copy(FIXTURES / name, shelf / name)
    database = tmp_path / "library.db"
    ingest([shelf], database, workers=1)       # indexed from the command line only
    conn = db.connect(database)
    assert db.list_sources(conn) == []

    (shelf / WELL).unlink()
    assert [b.path for b in prune.survey(conn).missing] == [str(shelf / WELL)]

    shutil.rmtree(shelf)                        # the drive is "unplugged"
    (tmp_path / "drive" / "other-files").mkdir()  # its parent is not empty
    found = prune.survey(conn)
    assert found.missing == [] and found.unreachable == {str(shelf): 2}


# --- command line ------------------------------------------------------------------

def test_prune_lists_first_and_removes_only_with_yes(library, capsys):
    books, database = library
    (books / PDF).unlink()

    assert main(["prune", "--db", str(database)]) == 0
    out = capsys.readouterr().out
    assert "1 book no longer on disk, with 5 recipes" in out and "nothing removed" in out
    conn = db.connect(database)
    assert len(_recipe_ids(conn, PDF)) == 5

    assert main(["prune", "--db", str(database), "--yes"]) == 0
    assert "removed 1 book and 5 recipes" in capsys.readouterr().out
    assert _recipe_ids(conn, PDF) == []
    assert main(["prune", "--db", str(database)]) == 0
    assert "no missing books" in capsys.readouterr().out


def test_prune_says_when_a_folder_was_left_alone(library, capsys):
    books, database = library
    for name in (WELL, LOOSE, PDF):
        (books / name).unlink()
    assert main(["prune", "--db", str(database), "--yes"]) == 0
    out = capsys.readouterr().out
    assert "left alone: 3 books under" in out and "no missing books" in out


# --- web -----------------------------------------------------------------------------

@pytest.fixture
def web(library, monkeypatch):
    _books, database = library
    monkeypatch.setenv("PANTRY_CHEF_DB", str(database))
    monkeypatch.setenv("PANTRY_CHEF_AUTO_INDEX", "off")
    from pantry_chef.web.app import app
    with TestClient(app) as client:
        yield client


def test_web_lists_and_removes_missing_books(web, library):
    books, _database = library
    assert web.get("/api/library/missing").json() == {
        "missing": [], "recipes": 0, "unreachable": []}

    (books / WELL).unlink()
    data = web.get("/api/library/missing").json()
    assert [b["path"] for b in data["missing"]] == [str(books / WELL)] and data["recipes"] == 5
    titles = [t["name"] for t in web.get("/api/stats").json()["book_titles"]]
    assert "The Small Kitchen (well)" in titles, "precondition: the menu still offers it"

    done = web.post("/api/library/missing/remove",
                    json={"book_ids": [b["id"] for b in data["missing"]]}).json()
    assert done["removed"] == {"books": 1, "recipes": 5} and done["missing"] == []
    titles = [t["name"] for t in web.get("/api/stats").json()["book_titles"]]
    assert "The Small Kitchen (well)" not in titles
    assert web.post("/api/library/missing/remove", json={"book_ids": []}).status_code == 422


def test_library_page_loads_the_missing_panel(web):
    page = web.get("/library").text
    assert 'id="missingPanel"' in page and "/static/missing.js" in page
    assert web.get("/static/missing.js").status_code == 200
