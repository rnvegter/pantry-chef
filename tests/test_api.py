"""Endpoint tests for the web layer, driven through the real FastAPI app."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).parent))

import make_fixtures

from pantry_chef.index import ingest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    """A test client pointed at a freshly indexed database."""
    make_fixtures.build_all(FIXTURES)
    db_file = tmp_path_factory.mktemp("api") / "api.db"
    ingest([FIXTURES], db_file, workers=1, force=True)

    import os
    os.environ["PANTRY_CHEF_DB"] = str(db_file)
    from pantry_chef.web.app import app
    with TestClient(app) as test_client:
        yield test_client
    os.environ.pop("PANTRY_CHEF_DB", None)


# --- search ----------------------------------------------------------------

def test_stats_endpoint(client):
    data = client.get("/api/stats").json()
    assert data["recipes"] == 15
    assert {"name", "recipes"} <= set(data["meals"][0])
    assert data["diets"] and data["allergens"]


def test_search_endpoint(client):
    data = client.post("/api/search", json={
        "have": ["chicken", "lemon", "garlic", "rosemary"]}).json()
    assert data["results"][0]["title"] == "Lemon and Garlic Roast Chicken"
    assert data["results"][0]["missing"] == []


def test_search_filters_combine(client):
    data = client.post("/api/search", json={
        "diets": ["vegetarian"], "free_from": ["gluten"], "meals": ["dessert"]}).json()
    for result in data["results"]:
        assert "vegetarian" in result["diets"]
        assert "gluten" not in result["allergens"]
        assert "dessert" in result["meals"]


def test_recipe_endpoint_uses_the_pantry(client):
    listing = client.post("/api/search", json={"have": ["dark chocolate"]}).json()
    recipe_id = listing["results"][0]["id"]

    blind = client.get(f"/api/recipe/{recipe_id}").json()
    informed = client.get(f"/api/recipe/{recipe_id}",
                          params={"have": "dark chocolate"}).json()

    def held(payload):
        return {i["canonical"] for i in payload["ingredients"]
                if i["have"] and not i["staple"]}

    assert "dark chocolate" in held(informed)
    assert "dark chocolate" not in held(blind)


def test_suggest_endpoint(client):
    assert client.get("/api/suggest", params={"q": ""}).json() == []
    names = [s["name"] for s in client.get("/api/suggest", params={"q": "chick"}).json()]
    assert "chicken" in names


def test_missing_recipe_is_404(client):
    assert client.get("/api/recipe/999999").status_code == 404


# --- library ---------------------------------------------------------------

def test_library_endpoint(client):
    data = client.get("/api/library").json()
    assert data["stats"]["books"] == 3
    assert data["sources"] == []
    assert data["job"]["status"] in {"idle", "done"}


def test_inspect_reports_contents(client):
    data = client.post("/api/library/inspect", json={"path": str(FIXTURES)}).json()
    assert data["ok"] and data["books"] == 3


def test_inspect_rejects_a_bad_path(client):
    assert not client.post(
        "/api/library/inspect", json={"path": "/nope/nowhere"}).json()["ok"]


def test_add_and_remove_a_source(client):
    added = client.post("/api/library/sources", json={"path": str(FIXTURES)})
    assert added.status_code == 200
    source_id = added.json()["id"]

    assert any(s["id"] == source_id for s in client.get("/api/library").json()["sources"])
    assert client.delete(f"/api/library/sources/{source_id}").status_code == 200
    assert client.get("/api/library").json()["sources"] == []


def test_adding_a_bad_folder_is_rejected(client):
    response = client.post("/api/library/sources", json={"path": "/nope/nowhere"})
    assert response.status_code == 400


def test_removing_an_unknown_source_is_404(client):
    assert client.delete("/api/library/sources/424242").status_code == 404


def test_indexing_with_no_folders_is_rejected(client):
    response = client.post("/api/library/index", json={})
    assert response.status_code == 400
    assert "add a folder" in response.json()["detail"]


def test_index_run_reports_progress_then_finishes(client):
    started = client.post("/api/library/index",
                          json={"paths": [str(FIXTURES)], "force": True})
    assert started.status_code == 200
    assert started.json()["status"] == "running"

    for _ in range(200):
        job = client.get("/api/library/job").json()
        if job["status"] != "running":
            break
        time.sleep(0.05)

    assert job["status"] == "done"
    assert job["indexed"] == 3
    assert job["percent"] == 100.0


def test_retrying_a_missing_file_is_404(client):
    response = client.post("/api/library/retry", json={"path": "/nope/gone.epub"})
    assert response.status_code == 404


def test_book_text_is_never_interpolated_unescaped():
    """Ingredient text comes out of a book nobody vetted and is written into
    the page with innerHTML, so every interpolation of it must go through
    esc(). A missed one is a stored XSS: an entity-encoded tag in an ingredient
    line survives parsing and executes when the recipe is rendered."""
    import re

    static = Path(__file__).resolve().parents[1] / "pantry_chef" / "web" / "static"
    # Fields carrying text that originated in a book.
    risky = re.compile(
        r"\$\{[^}]*\b\w+\.(display|canonical|name|value|title|book|section|line|label|amount|item)\b[^}]*\}")

    offenders = []
    for script in sorted(static.glob("*.js")):
        for number, line in enumerate(script.read_text().splitlines(), 1):
            # textContent assigns a string, it does not parse markup, so an
            # interpolation there is inert and needs no escaping.
            if ".textContent" in line:
                continue
            for match in risky.finditer(line):
                if "esc(" not in match.group(0):
                    offenders.append(f"{script.name}:{number}: {match.group(0)}")

    assert not offenders, "unescaped book text reaches the page:\n" + "\n".join(offenders)


def test_a_poisoned_book_reaches_the_api_as_inert_text(tmp_path):
    """The parser does not sanitise, and should not — escaping belongs at the
    point of rendering. This pins the payload's shape so the guard above is
    testing against something real."""
    import zipfile

    from pantry_chef.db import connect as db_connect
    from pantry_chef.index import ingest
    from pantry_chef.search import Query, search

    payload = "2 cups flour &lt;img src=x onerror=alert(1)&gt;"
    doc = ('<?xml version="1.0" encoding="utf-8"?><!DOCTYPE html>'
           '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>x</title></head>'
           '<body><h2>Poisoned Loaf</h2><p>Serves 4 | Total time: 30 minutes</p>'
           f'<h3>Ingredients</h3><ul><li>{payload}</li>'
           '<li>200 ml whole milk</li><li>2 large eggs</li><li>1 tsp fine salt</li>'
           '</ul><h3>Method</h3><p>Mix it.</p><p>Bake for 25 minutes.</p></body></html>')
    opf = ('<package xmlns="http://www.idpf.org/2007/opf" version="3.0" '
           'unique-identifier="i"><metadata '
           'xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Poisoned</dc:title>'
           '<dc:identifier id="i">x</dc:identifier></metadata><manifest>'
           '<item id="d" href="d.xhtml" media-type="application/xhtml+xml"/>'
           '</manifest><spine><itemref idref="d"/></spine></package>')
    container = ('<container version="1.0" '
                 'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
                 '<rootfile full-path="OEBPS/content.opf" '
                 'media-type="application/oebps-package+xml"/></rootfiles></container>')

    books = tmp_path / "books"
    books.mkdir()
    with zipfile.ZipFile(books / "poisoned.epub", "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", container)
        zf.writestr("OEBPS/content.opf", opf)
        zf.writestr("OEBPS/d.xhtml", doc)

    database = tmp_path / "poisoned.db"
    ingest([books], database, workers=1, force=True)
    results, _info = search(db_connect(database, read_only=True),
                            Query(have=["milk"], max_missing=9))
    displays = [i.display for r in results for i in r.ingredients]
    assert any("<img" in d for d in displays), "the payload should reach the API intact"


def test_security_headers_are_set(client):
    """The policy must forbid inline script, or an injected event handler
    still runs even when a sink is escaped."""
    headers = client.get("/").headers
    csp = headers["content-security-policy"]
    assert "script-src 'self'" in csp
    assert "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0]
    assert "default-src 'self'" in csp
    assert headers["x-content-type-options"] == "nosniff"

    # Including on errors, which is where headers usually go missing.
    assert "content-security-policy" in client.get("/api/recipe/999999").headers


def test_browsing_is_confined(client, tmp_path):
    """The picker is for finding your cookbooks, not for reading the disk."""
    for outside in ("/etc", "/", "/var/log"):
        listed = client.get("/api/library/browse", params={"path": outside}).json()
        assert not listed["ok"], outside

    # ... and inspect must refuse the same paths, or adding a source would be
    # the way around the limit.
    assert not client.post("/api/library/inspect", json={"path": "/etc"}).json()["ok"]
    assert client.post("/api/library/sources", json={"path": "/etc"}).status_code == 400


def test_browsing_allows_home(client):
    listed = client.get("/api/library/browse",
                        params={"path": str(Path.home())}).json()
    assert listed["ok"]


def test_browse_refuses_traversal_out_of_a_root(client):
    escape = str(Path.home()) + "/../../etc"
    assert not client.get("/api/library/browse", params={"path": escape}).json()["ok"]


def test_browse_lists_directories(client, monkeypatch):
    # The fixtures live outside home, so open that root explicitly — which is
    # the documented escape hatch for a server whose books sit in /srv.
    monkeypatch.setenv("PANTRY_CHEF_BROWSE_ROOTS", str(FIXTURES.parent))
    data = client.get("/api/library/browse",
                      params={"path": str(FIXTURES.parent)}).json()
    assert data["ok"]
    assert "fixtures" in [d["name"] for d in data["directories"]]


def test_pages_are_served(client):
    assert "Pantry" in client.get("/").text
    assert "Add a folder" in client.get("/library").text
    assert "Pantry Chef" in client.get("/recipe/1").text
    assert client.get("/static/app.css").status_code == 200


def test_page_scripts_are_external(client):
    """The Content-Security-Policy forbids inline script, so the pages must
    load theirs from a file — an inline block would silently stop running."""
    for page, script in (("/", "search.js"),
                         ("/library", "library.js"),
                         ("/recipe/1", "recipe.js")):
        html = client.get(page).text
        assert "<script>" not in html, page
        assert f'/static/{script}' in html, page
        assert client.get(f"/static/{script}").status_code == 200


# --- the recipe card -------------------------------------------------------

def _first_recipe_id(client, **body):
    return client.post("/api/search", json=body).json()["results"][0]["id"]


def test_recipe_defaults_to_metric(client):
    recipe_id = _first_recipe_id(client, title="linguine")
    data = client.get(f"/api/recipe/{recipe_id}").json()
    lines = " ".join(i["line"] for i in data["ingredients"])
    assert " g " in lines or " ml " in lines or "g " in lines


def test_recipe_can_show_the_books_own_units(client):
    recipe_id = _first_recipe_id(client, title="linguine")
    metric = client.get(f"/api/recipe/{recipe_id}").json()
    original = client.get(f"/api/recipe/{recipe_id}",
                          params={"units": "original"}).json()
    # The originals are preserved either way, so the toggle is lossless.
    assert [i["original"] for i in metric["ingredients"]] == \
           [i["original"] for i in original["ingredients"]]
    assert [i["line"] for i in original["ingredients"]] == \
           [i["original"] for i in original["ingredients"]]


def test_recipe_carries_everything_the_card_needs(client):
    recipe_id = _first_recipe_id(client, title="linguine")
    data = client.get(f"/api/recipe/{recipe_id}").json()
    for key in ("title", "book", "servings", "total_minutes", "difficulty",
                "steps", "ingredients", "meals", "diets", "allergens", "page"):
        assert key in data, key
    assert data["difficulty"] in {"Easy", "Medium", "Hard"}
    assert isinstance(data["steps"], list) and data["steps"]


def test_all_caps_titles_are_recased_for_display(client):
    data = client.post("/api/search", json={"limit": 50}).json()
    for result in data["results"]:
        assert not result["title"].isupper(), result["title"]
        assert "title_original" in result


def test_recipe_photo_is_served(client):
    listing = client.post("/api/search", json={"title": "linguine"}).json()
    recipe = listing["results"][0]
    assert recipe["has_image"]
    assert recipe["image_url"].startswith(f"/api/recipe/{recipe['id']}/image?v=")

    response = client.get(recipe["image_url"])
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.content[:2] == b"\xff\xd8"
    assert "max-age" in response.headers.get("cache-control", "")


def test_search_results_carry_a_thumbnail(client):
    """The results list shows a small photo, and it must actually be small."""
    import pymupdf

    listing = client.post("/api/search", json={"title": "linguine"}).json()
    recipe = listing["results"][0]
    assert recipe["thumb_url"].startswith(f"/api/recipe/{recipe['id']}/image?v=")
    assert recipe["thumb_url"].endswith("&size=thumb")

    thumb = client.get(recipe["thumb_url"])
    full = client.get(recipe["image_url"])
    assert thumb.status_code == 200
    assert thumb.headers["content-type"] == "image/jpeg"
    assert "max-age" in thumb.headers.get("cache-control", "")
    assert len(thumb.content) < len(full.content)
    pixmap = pymupdf.Pixmap(thumb.content)
    assert min(pixmap.width, pixmap.height) <= 240


def test_an_unknown_photo_size_is_refused(client):
    listing = client.post("/api/search", json={"title": "linguine"}).json()
    recipe_id = listing["results"][0]["id"]
    assert client.get(f"/api/recipe/{recipe_id}/image?size=huge").status_code == 422


def test_a_recipe_without_a_photo_says_so(client):
    # The loosely-structured fixture book and the PDF carry no images. Search
    # collapses the three editions of each dish and keeps the photographed
    # copy, so those recipes never reach a results list; ask for them by id.
    found = [client.get(f"/api/recipe/{i}") for i in range(1, 40)]
    without = [r.json() for r in found if r.status_code == 200 and not r.json()["has_image"]]
    assert without, "the fixtures should include recipes without a photo"
    for recipe in without:
        assert recipe["image_url"] is None
        assert recipe["thumb_url"] is None
        assert client.get(f"/api/recipe/{recipe['id']}/image").status_code == 404
        assert client.get(
            f"/api/recipe/{recipe['id']}/image?size=thumb").status_code == 404


def test_photo_for_an_unknown_recipe_is_404(client):
    assert client.get("/api/recipe/999999/image").status_code == 404


# --- facet counts on the filter buttons -------------------------------------

def test_search_returns_facets(client):
    data = client.post("/api/search", json={}).json()
    assert set(data["facets"]) == {"meal", "cuisine", "diet", "allergen"}
    assert data["facets"]["meal"]


def test_facets_track_the_filters(client):
    plain = client.post("/api/search", json={}).json()["facets"]["meal"]
    italian = client.post(
        "/api/search", json={"cuisines": ["italian"]}).json()["facets"]["meal"]
    assert sum(italian.values()) < sum(plain.values())


def test_facets_follow_a_relaxed_search(client):
    """When nothing matches exactly the search widens the tolerance and returns
    the wider set. Counting the original query would report zero of everything
    underneath a page full of results."""
    data = client.post("/api/search", json={
        "have": ["linguine"], "max_missing": 0, "max_minutes": 10}).json()
    if data.get("relaxed_to") is None:
        pytest.skip("this query did not need relaxing")
    assert data["results"]
    assert sum(data["facets"]["meal"].values()) > 0


def test_facet_counts_agree_with_filtering_by_them(client):
    facets = client.post("/api/search", json={}).json()["facets"]
    for meal, expected in facets["meal"].items():
        got = client.post("/api/search", json={"meals": [meal], "limit": 200}).json()
        # The listing collapses duplicate dishes; the facet counts recipes.
        assert len(got["results"]) + got["duplicates_collapsed"] == expected, meal


# --- autocomplete -----------------------------------------------------------

def test_complete_endpoint_per_field(client):
    titles = client.get("/api/complete", params={"field": "title", "q": "lem"}).json()
    assert titles and any("Lemon" in t["value"] for t in titles)
    assert {"value", "recipes"} <= set(titles[0])

    authors = client.get("/api/complete", params={"field": "author", "q": "cook"}).json()
    assert authors and authors[0]["value"] == "A. Cook"

    books = client.get("/api/complete", params={"field": "book", "q": "small"}).json()
    assert books and "Small Kitchen" in books[0]["value"]


def test_complete_ignores_a_single_letter(client):
    # One letter is someone mid-word; answering it is noise.
    assert client.get("/api/complete", params={"field": "author", "q": "a"}).json() == []


def test_empty_query_browses_the_library(client):
    """The pulldown opens with an empty query, and must come back with the
    list to choose from rather than nothing."""
    for field in ("author", "book", "title"):
        listed = client.get("/api/complete",
                            params={"field": field, "q": "", "limit": 50}).json()
        assert listed, field
        assert {"value", "recipes"} <= set(listed[0])

    # And browsing offers the real values, not a guess: each one still searches.
    for suggestion in client.get(
            "/api/complete", params={"field": "author", "q": ""}).json():
        assert client.post(
            "/api/search", json={"author": suggestion["value"]}).json()["results"]


def test_complete_suggestions_are_real_searches(client):
    """Every suggestion must be a value that actually returns results —
    otherwise picking one from the list would come back empty."""
    for suggestion in client.get(
            "/api/complete", params={"field": "author", "q": "cook"}).json():
        found = client.post("/api/search", json={"author": suggestion["value"]}).json()
        assert found["results"], suggestion["value"]

    for suggestion in client.get(
            "/api/complete", params={"field": "title", "q": "lem"}).json():
        found = client.post("/api/search", json={"title": suggestion["value"]}).json()
        assert found["results"], suggestion["value"]


def test_complete_titles_are_shown_recased(client):
    for suggestion in client.get(
            "/api/complete", params={"field": "title", "q": "lem"}).json():
        assert not suggestion["value"].isupper()


def test_complete_respects_the_limit(client):
    many = client.get("/api/complete",
                      params={"field": "title", "q": "a", "limit": 3}).json()
    assert len(many) <= 3


def test_complete_with_an_unknown_field_falls_back_to_titles(client):
    data = client.get("/api/complete", params={"field": "nonsense", "q": "lem"}).json()
    assert data and any("Lemon" in d["value"] for d in data)


# --- searching by title and author over HTTP --------------------------------

def test_search_by_title_and_author(client):
    by_title = client.post("/api/search", json={"title": "linguine"}).json()
    assert by_title["results"]

    by_author = client.post("/api/search", json={"author": "A. Cook"}).json()
    assert by_author["results"]

    nothing = client.post("/api/search", json={"author": "not a real author"}).json()
    assert nothing["results"] == []


def test_stats_offers_authors_and_books(client):
    data = client.get("/api/stats").json()
    assert data["authors"] and {"name", "recipes"} <= set(data["authors"][0])
    assert data["book_titles"]
    # The book *count* must survive alongside the book *titles*.
    assert isinstance(data["books"], int) and data["books"] == 3
