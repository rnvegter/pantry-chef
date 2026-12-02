"""Sending recipes to Mealie.

Mealie is played by a small in-process HTTP server that implements the five
calls the export makes, the way Mealie 3 answers them. What these tests pin
down: what a recipe looks like when it arrives, that nothing is sent twice
(including after a re-read of the library, and when Mealie already has a
recipe of that name), that a recipe deleted in Mealie is sent again, and that
a wrong token stops a long run at once instead of failing every recipe.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).parent))

import make_fixtures

from pantry_chef import mealie
from pantry_chef.db import connect
from pantry_chef.index import ingest
from pantry_chef.search import get_recipe

FIXTURES = Path(__file__).parent / "fixtures"
TOKEN = "test-token"


# --- a stand-in for Mealie ----------------------------------------------------------

class FakeMealie:
    """Recipes kept in a dict, served over real HTTP on a free port."""

    def __init__(self) -> None:
        self.recipes: dict[str, dict] = {}     # slug -> {"name", "data", "image"}
        self.token = TOKEN
        self.creates = 0
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _send(self, code: int, payload) -> None:
                body = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _authorised(self) -> bool:
                if self.headers.get("Authorization") != f"Bearer {fake.token}":
                    self._send(401, {"detail": "Unauthorized"})
                    return False
                return True

            def _body(self) -> bytes:
                return self.rfile.read(int(self.headers.get("Content-Length", 0)))

            def do_GET(self):
                if not self._authorised():
                    return
                url = urlparse(self.path)
                if url.path == "/api/users/self":
                    return self._send(200, {"groupSlug": "home"})
                if url.path == "/api/recipes":
                    term = parse_qs(url.query).get("search", [""])[0].lower()
                    items = [{"slug": s, "name": r["name"]} for s, r in fake.recipes.items()
                             if term in r["name"].lower()]
                    return self._send(200, {"items": items})
                match = re.fullmatch(r"/api/recipes/([^/]+)", url.path)
                if match:
                    recipe = fake.recipes.get(match.group(1))
                    return self._send(200, {"slug": match.group(1)}) if recipe else \
                        self._send(404, {"detail": "not found"})
                self._send(404, {"detail": "no route"})

            def do_POST(self):
                if not self._authorised():
                    return
                if self.path != "/api/recipes/create/html-or-json":
                    return self._send(404, {"detail": "no route"})
                request = json.loads(self._body())
                assert request["includeTags"] and request["includeCategories"]
                data = json.loads(request["data"])
                slug = re.sub(r"[^a-z0-9]+", "-", data["name"].lower()).strip("-")
                while slug in fake.recipes:
                    slug += "-1"
                fake.recipes[slug] = {"name": data["name"], "data": data, "image": None}
                fake.creates += 1
                self._send(201, slug)

            def do_PUT(self):
                if not self._authorised():
                    return
                match = re.fullmatch(r"/api/recipes/([^/]+)/image", self.path)
                if not match or match.group(1) not in fake.recipes:
                    return self._send(404, {"detail": "not found"})
                body = self._body()
                assert self.headers["Content-Type"].startswith("multipart/form-data; boundary=")
                assert b'name="extension"' in body and b'name="image"' in body
                fake.recipes[match.group(1)]["image"] = len(body)
                self._send(200, {"image": "abc"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def settings(self) -> mealie.Settings:
        return mealie.Settings(self.url, TOKEN)

    def by_name(self, name: str) -> dict:
        return next(r for r in self.recipes.values() if r["name"] == name)

    def close(self) -> None:
        self.server.shutdown()


@pytest.fixture
def fake():
    server = FakeMealie()
    yield server
    server.close()


@pytest.fixture(scope="module")
def library(tmp_path_factory):
    make_fixtures.build_all(FIXTURES)
    path = tmp_path_factory.mktemp("mealie") / "library.db"
    ingest([FIXTURES], path, workers=1, force=True)
    return path


@pytest.fixture
def db_file(library, tmp_path):
    """A private copy, since sending records what was sent."""
    target = tmp_path / "library.db"
    shutil.copy(library, target)
    return target


def _id(conn, title: str, book: str = "well") -> int:
    row = conn.execute(
        """SELECT r.id FROM recipes r JOIN books b ON b.id = r.book_id
           WHERE r.title = ? AND b.path LIKE ?""", (title, f"%{book}%")).fetchone()
    assert row, f"fixture recipe {title!r} not found"
    return int(row[0])


# --- what arrives ---------------------------------------------------------------------

def test_a_recipe_arrives_as_schema_org_with_categories_tags_and_metric(db_file):
    conn = connect(db_file)
    recipe = get_recipe(conn, _id(conn, "Weeknight Tomato Linguine"))
    assert recipe is not None
    data = mealie.to_schema_org(recipe, author="A. Cook")

    assert data["@type"] == "Recipe" and data["name"] == "Weeknight Tomato Linguine"
    assert data["description"].startswith("From The Small Kitchen (well) by A. Cook, page ")
    assert data["recipeYield"] == recipe.servings
    assert len(data["recipeIngredient"]) == len(recipe.ingredients)
    assert data["recipeInstructions"] and all(
        step["@type"] == "HowToStep" and step["text"] for step in data["recipeInstructions"])
    assert data["recipeCategory"] == [m.capitalize() for m in recipe.meals]
    tags = data["keywords"].split(", ")
    assert tags[0] == "The Small Kitchen (well)"            # filterable by book in Mealie
    assert "vegetarian" in tags and "pescatarian" not in tags
    assert "pescatarian" in recipe.diets                     # dropped on purpose, not missing


def test_ingredients_go_in_metric_and_original_units_on_request(db_file):
    conn = connect(db_file)
    recipe = get_recipe(conn, _id(conn, "Lemon and Garlic Roast Chicken"))
    assert recipe is not None
    original = mealie.to_schema_org(recipe, metric=False)["recipeIngredient"]
    metric = mealie.to_schema_org(recipe)["recipeIngredient"]
    assert original == [i.raw or i.display for i in recipe.ingredients]
    from pantry_chef.parse.metric import to_metric_line
    assert metric == [to_metric_line(line) for line in original]


def test_only_a_stated_time_is_sent(db_file):
    conn = connect(db_file)
    recipe = get_recipe(conn, _id(conn, "Weeknight Tomato Linguine"))
    assert recipe is not None and recipe.total_minutes
    recipe.time_source = "label"
    assert mealie.to_schema_org(recipe)["totalTime"] == f"PT{recipe.total_minutes}M"
    recipe.time_source = "estimated"
    assert "totalTime" not in mealie.to_schema_org(recipe)


def test_iso_durations():
    assert mealie._iso_minutes(95) == "PT1H35M"
    assert mealie._iso_minutes(60) == "PT1H"
    assert mealie._iso_minutes(20) == "PT20M"
    assert mealie._iso_minutes(0) is None and mealie._iso_minutes(None) is None


# --- sending ----------------------------------------------------------------------------

def test_send_creates_the_recipe_with_its_photo_and_remembers_it(db_file, fake):
    conn = connect(db_file)
    recipe_id = _id(conn, "Lemon and Garlic Roast Chicken")
    client = mealie.MealieClient(fake.settings())

    outcome = mealie.send_recipe(conn, client, recipe_id)
    assert outcome.status == "sent", outcome.message
    assert outcome.url == f"{fake.url}/g/home/r/{outcome.slug}"
    sent = fake.by_name("Lemon and Garlic Roast Chicken")
    assert sent["image"], "the book's photo should be uploaded"
    assert mealie.sent_to(conn, recipe_id) == mealie.Sent(outcome.slug, fake.url, outcome.url)

    again = mealie.send_recipe(conn, client, recipe_id)
    assert again.status == "already" and fake.creates == 1


def test_a_recipe_deleted_in_mealie_is_sent_again(db_file, fake):
    conn = connect(db_file)
    recipe_id = _id(conn, "Slow-Braised Beef Shin")
    client = mealie.MealieClient(fake.settings())
    first = mealie.send_recipe(conn, client, recipe_id)
    del fake.recipes[first.slug]

    second = mealie.send_recipe(conn, client, recipe_id)
    assert second.status == "sent" and fake.creates == 2


def test_a_recipe_of_the_same_name_already_in_mealie_is_linked_not_copied(db_file, fake):
    conn = connect(db_file)
    fake.recipes["my-flatbreads"] = {"name": "five-minute yoghurt flatbreads", "data": {},
                                     "image": None}
    outcome = mealie.send_recipe(conn, mealie.MealieClient(fake.settings()),
                                 _id(conn, "Five-Minute Yoghurt Flatbreads"))
    assert outcome.status == "linked" and outcome.slug == "my-flatbreads"
    assert fake.creates == 0


def test_the_same_recipe_in_two_books_is_sent_once(db_file, fake):
    """Three fixture books hold the same five recipes; Mealie gets one of each."""
    conn = connect(db_file)
    counts = mealie.send_many(conn, mealie.MealieClient(fake.settings()),
                              mealie.recipe_ids(conn))
    assert counts == {"sent": 5, "already": 0, "linked": 10, "failed": 0}
    assert len(fake.recipes) == 5


def test_what_was_sent_survives_a_re_read_of_the_library(db_file, fake):
    conn = connect(db_file)
    client = mealie.MealieClient(fake.settings())
    old_id = _id(conn, "Weeknight Tomato Linguine")
    mealie.send_recipe(conn, client, old_id)
    conn.close()

    ingest([FIXTURES], db_file, workers=1, force=True)
    conn = connect(db_file)
    new_id = _id(conn, "Weeknight Tomato Linguine")
    assert new_id != old_id, "a forced re-read should give the recipe a new id"
    assert new_id in mealie.exported(conn)
    assert mealie.send_recipe(conn, client, new_id).status == "already"
    assert fake.creates == 1


def test_a_refused_token_stops_the_run_at_once(db_file, fake):
    conn = connect(db_file)
    fake.token = "something-else"
    with pytest.raises(mealie.MealieError, match="401"):
        mealie.send_many(conn, mealie.MealieClient(fake.settings()), mealie.recipe_ids(conn))
    assert fake.creates == 0


def test_an_unreachable_server_is_explained():
    client = mealie.MealieClient(mealie.Settings("http://127.0.0.1:9", TOKEN), timeout=2)
    with pytest.raises(mealie.MealieError, match="cannot reach Mealie"):
        client.group_slug()


def test_recipe_selection_by_book(db_file):
    conn = connect(db_file)
    well = conn.execute("SELECT id FROM books WHERE path LIKE '%well%'").fetchone()[0]
    ids = mealie.recipe_ids(conn, book_ids=[well])
    assert len(ids) == 5
    assert mealie.recipe_ids(conn, book_ids=[]) == []
    assert len(mealie.recipe_ids(conn)) == 15


def test_settings_need_both_address_and_token(monkeypatch):
    monkeypatch.setenv(mealie.ENV_URL, "http://mealie.lan:9000/")
    monkeypatch.delenv(mealie.ENV_TOKEN, raising=False)
    assert mealie.settings_from_env() is None
    monkeypatch.setenv(mealie.ENV_TOKEN, " abc ")
    assert mealie.settings_from_env() == mealie.Settings("http://mealie.lan:9000", "abc")


# --- the command line -------------------------------------------------------------------

def test_cli_sends_a_book_and_skips_it_the_second_time(db_file, fake, monkeypatch, capsys):
    from pantry_chef.cli import main
    monkeypatch.setenv(mealie.ENV_URL, fake.url)
    monkeypatch.setenv(mealie.ENV_TOKEN, TOKEN)

    assert main(["mealie", "--db", str(db_file), "--book", "well"]) == 0
    assert "sent 5," in capsys.readouterr().out
    assert main(["mealie", "--db", str(db_file), "--book", "well", "--quiet"]) == 0
    assert "sent 0, already in Mealie 5" in capsys.readouterr().out
    assert fake.creates == 5


def test_cli_dry_run_needs_no_server(db_file, monkeypatch, capsys):
    from pantry_chef.cli import main
    monkeypatch.delenv(mealie.ENV_URL, raising=False)
    assert main(["mealie", "--db", str(db_file), "--all", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "15 recipes selected" in out and "Weeknight Tomato Linguine" in out


def test_cli_says_what_is_missing(db_file, monkeypatch, capsys):
    from pantry_chef.cli import main
    monkeypatch.delenv(mealie.ENV_URL, raising=False)
    assert main(["mealie", "--db", str(db_file), "--all"]) == 2
    assert "MEALIE_URL" in capsys.readouterr().err
    assert main(["mealie", "--db", str(db_file)]) == 2
    assert main(["mealie", "--db", str(db_file), "--book", "no such book"]) == 2


# --- the web app --------------------------------------------------------------------------

@pytest.fixture
def web(db_file, monkeypatch):
    monkeypatch.setenv("PANTRY_CHEF_DB", str(db_file))
    monkeypatch.setenv("PANTRY_CHEF_AUTO_INDEX", "off")
    from pantry_chef.web.app import app
    with TestClient(app) as test_client:
        yield test_client


def test_web_without_mealie_offers_nothing(web, db_file, monkeypatch):
    monkeypatch.delenv(mealie.ENV_URL, raising=False)
    info = web.get("/api/mealie").json()
    assert info["configured"] is False
    conn = connect(db_file)
    assert web.get(f"/api/recipe/{_id(conn, 'Weeknight Tomato Linguine')}").json()["mealie"] \
        is None
    response = web.post("/api/mealie/export", json={"book_ids": None})
    assert response.status_code == 409 and "MEALIE_URL" in response.json()["detail"]


def test_web_sends_one_recipe_and_then_links_to_it(web, db_file, fake, monkeypatch):
    monkeypatch.setenv(mealie.ENV_URL, fake.url)
    monkeypatch.setenv(mealie.ENV_TOKEN, TOKEN)
    conn = connect(db_file)
    recipe_id = _id(conn, "Weeknight Tomato Linguine")

    assert web.get(f"/api/recipe/{recipe_id}").json()["mealie"] == {"url": None}
    sent = web.post(f"/api/mealie/recipes/{recipe_id}").json()
    assert sent["status"] == "sent" and sent["url"].startswith(fake.url)
    assert web.get(f"/api/recipe/{recipe_id}").json()["mealie"] == {"url": sent["url"]}
    assert web.post("/api/mealie/recipes/999999").status_code == 404

    assert web.get("/api/mealie?check=true").json()["reachable"] is True
    fake.token = "revoked"
    check = web.get("/api/mealie?check=true").json()
    assert check["reachable"] is False and "401" in check["error"]
    failed = web.post(f"/api/mealie/recipes/{_id(conn, 'Slow-Braised Beef Shin')}")
    assert failed.status_code == 502 and "401" in failed.json()["detail"]


def test_web_exports_a_book_in_the_background(web, db_file, fake, monkeypatch):
    monkeypatch.setenv(mealie.ENV_URL, fake.url)
    monkeypatch.setenv(mealie.ENV_TOKEN, TOKEN)
    conn = connect(db_file)
    well = conn.execute("SELECT id FROM books WHERE path LIKE '%well%'").fetchone()[0]

    job = web.post("/api/mealie/export", json={"book_ids": [well]}).json()
    assert job["total"] == 5 and job["label"] == "The Small Kitchen (well)"
    mealie.manager.wait(30)
    done = web.get("/api/mealie").json()["job"]
    assert done["state"] == "done" and done["counts"]["sent"] == 5 and done["done"] == 5

    books = {b["id"]: b for b in web.get("/api/mealie/books").json()["books"]}
    assert books[well]["n_sent"] == 5 and books[well]["n_recipes"] == 5
    assert sum(b["n_sent"] for b in books.values()) == 5

    # The other two books hold the same recipes: linked, and not listed as problems.
    web.post("/api/mealie/export", json={"book_ids": None})
    mealie.manager.wait(30)
    everything = web.get("/api/mealie").json()["job"]
    assert everything["counts"] == {"sent": 0, "already": 5, "linked": 10, "failed": 0}
    assert everything["problems"] == []


def test_web_export_reports_a_refused_token(web, fake, monkeypatch):
    monkeypatch.setenv(mealie.ENV_URL, fake.url)
    monkeypatch.setenv(mealie.ENV_TOKEN, TOKEN)
    fake.token = "revoked"
    web.post("/api/mealie/export", json={"book_ids": None})
    mealie.manager.wait(30)
    job = web.get("/api/mealie").json()["job"]
    assert job["state"] == "failed" and "401" in job["error"] and fake.creates == 0


def test_library_page_loads_the_mealie_panel(web):
    page = web.get("/library").text
    assert 'id="mealiePanel"' in page and "/static/mealie.js" in page
    assert web.get("/static/mealie.js").status_code == 200
